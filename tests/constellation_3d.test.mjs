import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

import {
  computeNode3DCoords,
  computeViewportNdcOffset,
  LAYER_Z_SPAN,
  lookAtMat4,
  multiplyMat4,
  OrbitCamera3D,
  perspectiveMat4,
  pickEdge3D,
  pickNode3D,
  SEMANTIC_Z_HALF,
  TIMELINE_Z_HALF,
  Z_MODES,
} from "../src/hakimi_memory/inspector_ui/constellation_3d_math.js";
import {
  Constellation3DView,
  entityMagnitude,
  isWebGL2Supported,
} from "../src/hakimi_memory/inspector_ui/constellation_3d.js";
import { chooseStreams, FocusStreams, streamCurve, streamLimit } from "../src/hakimi_memory/inspector_ui/constellation_3d_focus.js";
import { BinaryCoreLayer } from "../src/hakimi_memory/inspector_ui/constellation_core.js";

/* ---------- Test Fixtures ---------- */

function buildSampleGraph() {
  const tsOld = Date.UTC(2025, 0, 15) / 1000;
  const tsMid = Date.UTC(2025, 6, 15) / 1000;
  const tsNew = Date.UTC(2026, 1, 15) / 1000;

  const boiser = { id: "entity:boiser", kind: "entity", label: "BOISER", x: -40, y: 0, degree: 12 };
  const hakimi = { id: "entity:hakimi", kind: "entity", label: "哈基米", x: 40, y: 0, degree: 12 };
  const factA = {
    id: "fact:a",
    kind: "fact",
    label: "WebGL2 Architecture",
    x: 160,
    y: -80,
    heat: 5,
    degree: 4,
    nebulaTopic: "t0",
    valid_from: tsNew,
  };
  const factB = {
    id: "fact:b",
    kind: "fact",
    label: "SQLite Storage",
    x: -180,
    y: 90,
    heat: 3,
    degree: 3,
    nebulaTopic: "t1",
    created_at: tsOld,
  };
  const factTopicFallback = {
    id: "fact:fallback",
    kind: "fact",
    label: "Topic Fallback Fact",
    x: 190,
    y: -60,
    heat: 2,
    degree: 2,
    nebulaTopic: "t0",
    updated_at: tsMid,
  };
  const entDomain = {
    id: "entity:gpu",
    kind: "entity",
    label: "WebGL2",
    x: 170,
    y: -70,
    degree: 5,
    nebulaTopic: "t0",
    created_at: tsMid,
  };
  const selfNode = {
    id: "self:1",
    kind: "self_fact",
    zone: "self",
    label: "Hakimi Self Note",
    x: -110,
    y: -140,
    heat: 4,
    meta: { self_cluster_id: "self:craft", homing_mode: "independent" },
    created_at: tsMid,
  };
  const knowDoc = {
    id: "knowledge:doc1",
    kind: "knowledge_doc",
    zone: 4,
    label: "Thesis Draft",
    x: 240,
    y: 120,
    pinned: true,
    created_at: tsNew,
  };
  const knowCard = {
    id: "knowledge:card1",
    kind: "knowledge_card",
    zone: 4,
    label: "Shader Note",
    x: -240,
    y: -120,
    created_at: tsMid,
  };
  const notebook = {
    id: "notebook:1",
    kind: "notebook",
    label: "Evergreen Pin",
    x: 80,
    y: 140,
    pinned: true,
    created_at: tsNew,
  };
  const note = {
    id: "note:1",
    kind: "note",
    label: "Quick Idea",
    x: 90,
    y: 130,
    created_at: tsMid,
  };
  const eventOld = {
    id: "event:1",
    kind: "event",
    label: "Raw Turn 1",
    x: -175,
    y: 95,
    created_at: tsOld,
  };
  const convNode = {
    id: "conversation:c1",
    kind: "conversation",
    label: "Dialogue Thread",
    x: 150,
    y: -90,
    created_at: tsMid,
  };
  const missingXY = {
    id: "episode:noxy",
    kind: "episode",
    label: "Missing Coords Episode",
    x: Number.NaN,
    y: undefined,
    created_at: tsMid,
  };

  const nodes = [
    boiser,
    hakimi,
    factA,
    factB,
    factTopicFallback,
    entDomain,
    selfNode,
    knowDoc,
    knowCard,
    notebook,
    note,
    eventOld,
    convNode,
    missingXY,
  ];
  const nodeById = new Map(nodes.map((n) => [n.id, n]));
  const edges = [
    { id: "e:1", source: "entity:gpu", target: "fact:a", kind: "entity_fact" },
    { id: "e:2", source: "entity:gpu", target: "fact:fallback", kind: "entity_fact" },
    { id: "e:3", source: "event:1", target: "fact:b", kind: "evidence" },
    { id: "e:4", source: "knowledge:doc1", target: "fact:a", kind: "knowledge_memory" },
    {
      id: "e:dup:a:b",
      source: "fact:a",
      target: "fact:b",
      kind: "duplicate",
      xray_only: true,
      meta: { duplicate_fact_id: "a", canonical_fact_id: "b", similarity: 0.91 },
    },
  ];
  const adjacency = new Map();
  for (const e of edges) {
    if (e.xray_only) continue;
    if (!adjacency.has(e.source)) adjacency.set(e.source, new Set());
    if (!adjacency.has(e.target)) adjacency.set(e.target, new Set());
    adjacency.get(e.source).add(e.target);
    adjacency.get(e.target).add(e.source);
  }

  const coreIds = new Set([boiser.id, hakimi.id]);
  const graph = {
    getNodeSprite(theme, kind, bucket, variant) { return { theme, kind, bucket, variant }; },
    nodes,
    nodeById,
    edges,
    adjacency,
    coreIds,
    width: 1280,
    height: 760,
    viewportInsets: { top: 16, right: 16, bottom: 72, left: 300 },
    timeRange: { min_ts: tsOld, max_ts: tsNew, now_ts: tsNew },
    selectedId: null,
    searchHits: new Map(),
    searchPathEdges: new Set(),
    xrayMode: true,
    onlyIssues: false,
    duplicateNodes: new Set(["fact:a", "fact:b"]),
    reducedMotion: false,
    physicsPaused: false,
    atlas: { enabled: false, data: null },
    topicMap: {
      version: 1,
      group_count: 2,
      topic_z: [0.8, -0.75],
      node_z: {
        "fact:a": 0.85,
        "fact:b": -0.7,
      },
      by_node: {
        "fact:a": [0],
        "fact:fallback": [0],
        "fact:b": [1],
      },
    },
    galaxyState: {
      chartRadius: 280,
      core: {
        boiserNode: boiser,
        hakimiNode: hakimi,
        coreIds,
        binaryRadius: 48,
        baseAngle: 0.3,
        omega: 0.25,
      },
      nebulae: [
        { key: "t0", name: "WebGL 渲染", hue: 196, x: 170, y: -70, rx: 95, ry: 85, sourceTopic: 0 },
        { key: "t1", name: "存储架构", hue: 268, x: -180, y: 90, rx: 90, ry: 80, sourceTopic: 1 },
      ],
    },
    callbacks: {},
    isNodeVisible: () => true,
    isEdgeVisible: () => true,
    getNodeTemporalState: () => ({
      visible: true,
      activeAtTime: true,
      historicalActive: false,
      supersededGhost: false,
    }),
    clearSelection() {
      this.selectedId = null;
    },
  };
  return graph;
}

function createMockWebGL2Context() {
  let idSeq = 1;
  const calls = {
    createShader: 0,
    compileShader: 0,
    linkProgram: 0,
    stamps: [],
    mipmaps: 0,
    deleteTexture: 0,
    createBuffer: 0,
    bufferData: 0,
    drawArrays: 0,
    deleteProgram: 0,
    deleteBuffer: 0,
    clearColor: null,
    viewport: null,
    useProgram: 0,
  };
  const gl = {
    VERTEX_SHADER: 0x8b31,
    FRAGMENT_SHADER: 0x8b30,
    COMPILE_STATUS: 0x8b81,
    LINK_STATUS: 0x8b82,
    ARRAY_BUFFER: 0x8892,
    STATIC_DRAW: 0x88e4,
    DYNAMIC_DRAW: 0x88e8,
    FLOAT: 0x1406,
    POINTS: 0x0000,
    LINES: 0x0001,
    TRIANGLES: 0x0004,
    BLEND: 0x0be2,
    DEPTH_TEST: 0x0b71,
    LEQUAL: 0x0203,
    SRC_ALPHA: 0x0302,
    ONE_MINUS_SRC_ALPHA: 0x0303,
    ONE: 1,
    COLOR_BUFFER_BIT: 0x4000,
    DEPTH_BUFFER_BIT: 0x0100,

    _calls: calls,
    _lost: false,
    isContextLost() {
      return this._lost;
    },
    createShader(type) {
      calls.createShader += 1;
      return { id: idSeq++, type };
    },
    shaderSource() {},
    compileShader() {
      calls.compileShader += 1;
    },
    getShaderParameter() {
      return true;
    },
    getShaderInfoLog() {
      return "";
    },
    deleteShader() {},
    createProgram() {
      return { id: idSeq++ };
    },
    attachShader() {},
    linkProgram() {
      calls.linkProgram += 1;
    },
    getProgramParameter() {
      return true;
    },
    getProgramInfoLog() {
      return "";
    },
    deleteProgram() {
      calls.deleteProgram += 1;
    },
    getAttribLocation(_prog, name) {
      return name ? name.length % 6 : 0;
    },
    getUniformLocation(_prog, name) {
      return { name };
    },
    createTexture() { return { id: idSeq++ }; },
    deleteTexture() { calls.deleteTexture++; },
    bindTexture() {},
    texStorage3D() {},
    texParameteri() {},
    pixelStorei() {},
    texSubImage3D(_target, _level, _x, _y, layer, _w, _h, _depth, _fmt, _type, tile) {
      calls.stamps.push({ layer, ...tile.getContext("2d").sprite });
    },
    generateMipmap() { calls.mipmaps++; },
    createBuffer() {
      calls.createBuffer += 1;
      return { id: idSeq++ };
    },
    deleteBuffer() {
      calls.deleteBuffer += 1;
    },
    bindBuffer() {},
    bufferData() {
      calls.bufferData += 1;
    },
    createVertexArray() {
      return { id: idSeq++ };
    },
    deleteVertexArray() {},
    bindVertexArray() {},
    enableVertexAttribArray() {},
    vertexAttribPointer() {},
    viewport(x, y, w, h) {
      calls.viewport = [x, y, w, h];
    },
    clearColor(r, g, b, a) {
      calls.clearColor = [r, g, b, a];
    },
    clear() {},
    enable() {},
    disable() {},
    depthMask() {},
    depthFunc() {},
    blendFunc() {},
    blendFuncSeparate() {},
    useProgram() {
      calls.useProgram += 1;
    },
    uniformMatrix4fv() {},
    uniform3f() {},
    uniform2f() {},
    uniform1f() {},
    uniform1i() {},
    drawArrays() {
      calls.drawArrays += 1;
    },
  };
  return gl;
}

function createMockCanvas(glContext = null, { width = 1280, height = 760 } = {}) {
  const listeners = new Map();
  const ctx2d = {
    save() {},
    restore() {},
    drawImage(sprite) { this.sprite = sprite; },
    setTransform() {},
    clearRect() {},
    translate() {},
    rotate() {},
    beginPath() {},
    arc() {},
    moveTo() {},
    lineTo() {},
    quadraticCurveTo() {},
    bezierCurveTo() {},
    rect() {},
    clip() {},
    fillRect() {},
    createRadialGradient() { return { addColorStop() {} }; },
    closePath() {},
    stroke() {},
    fill() {},
    strokeText() {},
    fillText() {},
    setLineDash() {},
    createLinearGradient() {
      return { addColorStop() {} };
    },
    measureText(str) {
      return { width: String(str || "").length * 7 };
    },
  };

  return {
    width,
    height,
    ownerDocument: { createElement: () => createMockCanvas() },
    style: {},
    _listeners: listeners,
    getBoundingClientRect() {
      return { left: 0, top: 0, width, height };
    },
    getContext(kind) {
      if (kind === "webgl2") return glContext;
      if (kind === "2d") return ctx2d;
      return null;
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(fn);
    },
    removeEventListener(type, fn) {
      listeners.get(type)?.delete(fn);
    },
    dispatch(type, ev = {}) {
      for (const fn of listeners.get(type) || []) fn(ev);
    },
  };
}

/* ---------- 1. computeNode3DCoords Tests ---------- */

describe("WebGL reproduction of the original 2D star atlas", () => {
  it("uses the chart cache and preserves magnitude, document modality and conditional markers", () => {
    const graph = buildSampleGraph();
    const gl = createMockWebGL2Context();
    const view = new Constellation3DView(createMockCanvas(gl), createMockCanvas(), graph);
    const doc = graph.nodes.find(n => n.kind === "knowledge_doc");
    doc.meta = { ...doc.meta, modality: "IMAGE" };
    const hub = graph.nodeById.get("entity:gpu");
    hub.magBucket = 0;
    const notebook = graph.nodes.find(n => n.kind === "notebook");
    notebook.pinned = true;
    const self = graph.nodes.find(n => n.kind === "self_fact");
    self.has_public_lens = true;
    try {
      assert.ok(view.activate());
      view._renderFrame();
      const { stamps } = gl._calls;
      assert.ok(stamps.some(s => s.kind === "entity" && s.bucket === 0));
      assert.ok(stamps.some(s => s.kind === "knowledge_media"));
      assert.ok(stamps.every(s => s.theme === "dark" && s.variant === "normal"));
      assert.ok([...view._starAtlas.layers.keys()].some(k => k.endsWith("pin")));
      assert.ok([...view._starAtlas.layers.keys()].some(k => k.endsWith("lens")));
      const count = stamps.length;
      const mipmaps = gl._calls.mipmaps;
      view.highlightKind("entity");
      view._renderFrame();
      view.camera.orbit(38, -20);
      view._renderFrame();
      assert.equal(stamps.length, count);
      assert.equal(gl._calls.mipmaps, mipmaps);
      view.setTheme("light");
      view._renderFrame();
      assert.equal(gl._calls.deleteTexture, 1);
      assert.equal(stamps.length, 2 * count);
      assert.ok(stamps.slice(count).every(s => s.theme === "light"));
    } finally {
      view.destroy();
    }
    assert.equal(gl._calls.deleteTexture, 2);
  });
});

describe("computeNode3DCoords (semantic, timeline, layers)", () => {
  it("exports frozen Z_MODES list", () => {
    assert.deepEqual(Z_MODES, ["semantic", "timeline", "layers"]);
    assert.ok(Object.isFrozen(Z_MODES));
  });

  it("semantic mode uses backend node_z, topic_z fallback, tilted Zone K ring, core at z=0, and entity centroid Z", () => {
    const graph = buildSampleGraph();
    const res = computeNode3DCoords(graph, "semantic");

    assert.equal(res.coords.size, graph.nodes.length);
    for (const [id, pt] of res.coords.entries()) {
      assert.ok(Number.isFinite(pt.x) && Number.isFinite(pt.y) && Number.isFinite(pt.z), `non-finite coord for ${id}`);
    }

    // Core nodes anchored at z = 0
    assert.equal(res.coords.get("entity:boiser").z, 0);
    assert.equal(res.coords.get("entity:hakimi").z, 0);

    // Direct backend node_z respected with exact scaling
    assert.ok(Math.abs(res.coords.get("fact:a").z - 0.85 * SEMANTIC_Z_HALF) < 1e-6);
    assert.ok(Math.abs(res.coords.get("fact:b").z - -0.7 * SEMANTIC_Z_HALF) < 1e-6);

    // Topic fallback uses topic_z[0] = 0.8 + bounded deterministic micro-spread
    const fallbackZ = res.coords.get("fact:fallback").z;
    assert.ok(fallbackZ > 0.5 * SEMANTIC_Z_HALF && fallbackZ <= SEMANTIC_Z_HALF);

    // Entity without node_z sits near centroid Z of its neighbor facts (fact:a & fact:fallback -> high positive Z)
    const entZ = res.coords.get("entity:gpu").z;
    const expectedMean = (res.coords.get("fact:a").z + fallbackZ) * 0.5;
    assert.ok(Math.abs(entZ - expectedMean) <= 2.0, `entity Z ${entZ} should track neighbor fact mean ${expectedMean}`);

    // Zone K nodes sit on tilted 3D orbital ring (opposite angles have opposite-sign ring tilt)
    const zkDocZ = res.coords.get("knowledge:doc1").z;
    const zkCardZ = res.coords.get("knowledge:card1").z;
    assert.ok(Math.abs(zkDocZ - zkCardZ) > 4.0, "opposite Zone K nodes should diverge along tilted orbital ring");

    // Self cluster has deterministic non-NaN 3D offset
    const res2 = computeNode3DCoords(graph, "semantic");
    assert.equal(res.coords.get("self:1").z, res2.coords.get("self:1").z);

    // Bounds are finite and positive radius
    assert.ok(Number.isFinite(res.bounds.radius) && res.bounds.radius > 10);
    assert.ok(res.strata.some((s) => s.kind === "knowledge_ring"));
  });

  it("timeline mode maps oldest to -Z, newest to +Z, core at z=0, and emits 4-6 YYYY-MM strata", () => {
    const graph = buildSampleGraph();
    const res = computeNode3DCoords(graph, "timeline");

    assert.equal(res.coords.get("entity:boiser").z, 0);
    assert.equal(res.coords.get("entity:hakimi").z, 0);

    const zOld = res.coords.get("fact:b").z;
    const zMid = res.coords.get("fact:fallback").z;
    const zNew = res.coords.get("fact:a").z;

    assert.ok(Math.abs(zOld - -TIMELINE_Z_HALF) < 1e-3, `oldest should be near -${TIMELINE_Z_HALF}, got ${zOld}`);
    assert.ok(Math.abs(zNew - TIMELINE_Z_HALF) < 1e-3, `newest should be near +${TIMELINE_Z_HALF}, got ${zNew}`);
    assert.ok(zOld < zMid && zMid < zNew, "timeline ordering must be strictly monotonic oldest < mid < newest");

    assert.ok(res.strata.length >= 4 && res.strata.length <= 6);
    for (const s of res.strata) {
      assert.match(s.label, /^\d{4}-\d{2}$/, `expected YYYY-MM label, got ${s.label}`);
      assert.ok(Number.isFinite(s.z));
      assert.ok(typeof s.color === "string" && s.color.length > 0);
    }
    assert.equal(res.strata[0].label, "2025-01");
    assert.equal(res.strata[res.strata.length - 1].label, "2026-02");
  });

  it("timeline mode emits unique day-precision labels for short spans (<180d) both same-year and cross-year", () => {
    // Same-year short span (20 days within Dec 2026) -> MM-DD unique labels
    const graphSameYr = buildSampleGraph();
    const t0 = Date.UTC(2026, 11, 1) / 1000;
    const t1 = Date.UTC(2026, 11, 21) / 1000;
    graphSameYr.timeRange = { min_ts: t0, max_ts: t1, now_ts: t1 };
    const resSame = computeNode3DCoords(graphSameYr, "timeline");
    assert.equal(resSame.strata.length, 5);
    const sameLabels = resSame.strata.map((s) => s.label);
    assert.equal(new Set(sameLabels).size, sameLabels.length, `expected unique short-span labels, got ${sameLabels.join(", ")}`);
    for (const lbl of sameLabels) {
      assert.match(lbl, /^\d{2}-\d{2}$/, `expected MM-DD label for same-year short span, got ${lbl}`);
    }
    assert.equal(sameLabels[0], "12-01");
    assert.equal(sameLabels[sameLabels.length - 1], "12-21");

    // Cross-year short span (60 days Dec 2025 -> Jan 2026) -> YYYY-MM-DD unique labels
    const graphCrossYr = buildSampleGraph();
    const c0 = Date.UTC(2025, 11, 1) / 1000;
    const c1 = Date.UTC(2026, 0, 30) / 1000;
    graphCrossYr.timeRange = { min_ts: c0, max_ts: c1, now_ts: c1 };
    const resCross = computeNode3DCoords(graphCrossYr, "timeline");
    const crossLabels = resCross.strata.map((s) => s.label);
    assert.equal(new Set(crossLabels).size, crossLabels.length);
    for (const lbl of crossLabels) {
      assert.match(lbl, /^\d{4}-\d{2}-\d{2}$/, `expected YYYY-MM-DD for cross-year short span, got ${lbl}`);
    }
  });

  it("layers mode cleanly separates Layer 1 (Top), Layer 2 (Middle), and Layer 0 (Bottom) with 3 Chinese strata", () => {
    const graph = buildSampleGraph();
    const res = computeNode3DCoords(graph, "layers");

    // Top stratum (+LAYER_Z_SPAN): core, notebook, note, knowledge_doc, knowledge_card
    for (const id of ["entity:boiser", "entity:hakimi", "notebook:1", "note:1", "knowledge:doc1", "knowledge:card1"]) {
      const z = res.coords.get(id).z;
      assert.ok(z >= LAYER_Z_SPAN - 3, `${id} should be on Top Layer 1 (+${LAYER_Z_SPAN}), got ${z}`);
    }

    // Middle stratum (0): fact, entity (non-core), self_fact, episode
    for (const id of ["fact:a", "fact:b", "entity:gpu", "self:1", "episode:noxy"]) {
      const z = res.coords.get(id).z;
      assert.ok(Math.abs(z) <= 7, `${id} should be on Middle Layer 2 (0), got ${z}`);
    }

    // Bottom stratum (-LAYER_Z_SPAN): event, conversation
    for (const id of ["event:1", "conversation:c1"]) {
      const z = res.coords.get(id).z;
      assert.ok(z <= -LAYER_Z_SPAN + 3, `${id} should be on Bottom Layer 0 (-${LAYER_Z_SPAN}), got ${z}`);
    }

    assert.equal(res.strata.length, 3);
    assert.equal(res.strata[0].z, LAYER_Z_SPAN);
    assert.equal(res.strata[0].label, "Layer 1 常青 & 知识舱");
    assert.equal(res.strata[1].z, 0);
    assert.equal(res.strata[1].label, "Layer 2 语义图谱 & 四区");
    assert.equal(res.strata[2].z, -LAYER_Z_SPAN);
    assert.equal(res.strata[2].label, "Layer 0 不可变原话星尘");
  });
});

/* ---------- 2. OrbitCamera3D & Matrix Math Tests ---------- */

describe("OrbitCamera3D & 4x4 projection math", () => {
  it("builds finite 4x4 column-major perspective, lookAt, and multiplied viewProj matrices", () => {
    const p = perspectiveMat4((46 * Math.PI) / 180, 16 / 9, 0.5, 6000);
    const v = lookAtMat4([0, -250, 100], [0, 0, 0], [0, 0, 1]);
    const vp = multiplyMat4(p, v);
    assert.equal(vp.length, 16);
    for (let i = 0; i < 16; i += 1) {
      assert.ok(Number.isFinite(vp[i]), `vp[${i}] is not finite`);
    }
    assert.equal(p[11], -1);
  });

  it("centers 3D galaxy target directly inside the unobstructed sky right of the left sidebar", () => {
    const cam = new OrbitCamera3D();
    const width = 1440;
    const height = 900;
    const insets = { left: 300, right: 16, top: 16, bottom: 72 };
    const off = computeViewportNdcOffset(width, height, insets);
    const expectedCenterX = 300 + (width - 300 - 16) * 0.5; // 862px (> 720px canvas midpoint)
    const expectedCenterY = 16 + (height - 16 - 72) * 0.5;  // 422px

    assert.ok(off.ndcX > 0.15, "left sidebar should push projection principal point to +ndcX");

    cam.fitBounds({ cx: 0, cy: 0, cz: 0, radius: 110 }, width, height, insets, { immediate: true });
    assert.ok(Math.abs(cam.yaw - -0.42) < 1e-6);
    assert.ok(Math.abs(cam.pitch - 0.44) < 1e-6);

    const originProj = cam.projectPoint(0, 0, 0, width, height, insets);
    assert.equal(originProj.visible, true);
    assert.ok(Math.abs(originProj.sx - expectedCenterX) < 0.5, `expected sx≈${expectedCenterX}, got ${originProj.sx}`);
    assert.ok(Math.abs(originProj.sy - expectedCenterY) < 0.5, `expected sy≈${expectedCenterY}, got ${originProj.sy}`);
    assert.ok(originProj.sx > width * 0.5 + 100, "target origin must shift clearly into free sky right of sidebar");
  });

  it("fits actual projected points inside the unobscured sky for each mode and aspect", () => {
    const graph = buildSampleGraph();
    const camera = new OrbitCamera3D();
    for (const [width, height, left, right, top, bottom] of [
      [1440, 900, 300, 16, 72, 81],
      [1280, 720, 300, 418, 72, 81],
      [390, 844, 16, 16, 128, 123],
      [320, 568, 16, 16, 128, 123],
    ]) {
      const insets = { left, right, top, bottom };
      for (const mode of Z_MODES) {
        const { coords, bounds } = computeNode3DCoords(graph, mode, width < 500 ? 2.6 : 1);
        camera.fitBounds(bounds, width, height, insets, { immediate: true, mode, coords });
        assert.equal(camera.getEquivalentZoom(), 1);
        for (const [id, pt] of coords) {
          const p = camera.projectPoint(pt.x, pt.y, pt.z, width, height, insets);
          const desc = mode + " " + width + "px " + id;
          assert.ok(p.visible && p.sx >= left + 10 && p.sx <= width - right - 10, desc);
          assert.ok(p.sy >= top + 10 && p.sy <= height - bottom - 10, desc);
        }
      }
    }
  });

  it("applies portrait spacing to guide planes and their members, preserving the time scale", () => {
    const graph = buildSampleGraph();
    for (const mode of Z_MODES) {
      const base = computeNode3DCoords(graph, mode);
      const tall = computeNode3DCoords(graph, mode, 2.4);
      const scale = mode === "semantic" ? 1 : 2.4;
      for (const [id, { x, y, z }] of base.coords) {
        assert.deepEqual(tall.coords.get(id), { x, y, z: z * scale });
      }
      assert.deepEqual(tall.strata, base.strata.map(s => ({ ...s, z: s.z * scale })));
    }
  });

  it("clamps pitch to [-1.48, 1.48], clamps distance, pans cleanly, and converges flyTo to idle (step() -> false)", () => {
    const cam = new OrbitCamera3D({ minDist: 20, maxDist: 1000, distance: 300 });
    cam.orbit(100, 99999);
    assert.equal(cam._goalPitch, 1.48);
    cam.orbit(-50, -99999);
    assert.equal(cam._goalPitch, -1.48);

    cam.dolly(0.001);
    assert.equal(cam._goalDist, 20);
    cam.dolly(10000);
    assert.equal(cam._goalDist, 1000);

    const prevTx = cam._goalTarget[0];
    cam.pan(80, -40, 1280, 720);
    assert.notEqual(cam._goalTarget[0], prevTx);

    cam.flyTo(45, -30, 22, 90);
    let steps = 0;
    let moving = true;
    while (moving && steps < 240) {
      moving = cam.step(1 / 60);
      steps += 1;
    }
    assert.equal(moving, false, "camera must converge to idle so 0-FPS sleep engages");
    assert.ok(Math.abs(cam.target[0] - 45) < 1e-2);
    assert.ok(Math.abs(cam.target[1] - -30) < 1e-2);
    assert.ok(Math.abs(cam.target[2] - 22) < 1e-2);
    assert.ok(Math.abs(cam.distance - 90) < 1e-2);
  });
});

/* ---------- 3. Picking Tests ---------- */

describe("pickNode3D and pickEdge3D", () => {
  it("picks the visible black hole over foreground dust, and respects a highlighted type beyond the horizon", () => {
    const disc = { node: { id: "core" }, sx: 80, sy: 80, depth: 205, radiusPx: 13, isCore: true };
    const dust = { node: { id: "dust" }, sx: 89, sy: 80, depth: 120, radiusPx: 2.4 };
    const star = { node: { id: "star" }, sx: 99, sy: 80, depth: 190, radiusPx: 3, highlighted: true };
    assert.equal(pickNode3D(89, 80, [dust, star, disc]), disc.node);
    assert.equal(pickNode3D(96, 80, [disc, star, dust]), star.node);
    assert.equal(pickNode3D(96, 80, [disc, { ...star, highlighted: false }, dust]), dust.node);
  });

  it("prefers closer-to-camera depth on overlapping stars, breaks depth ties by screen distance, and respects hitRadiusPx", () => {
    const front = { id: "front" };
    const back = { id: "back" };
    const beside = { id: "beside" };
    const hidden = { id: "hidden" };

    const projected = [
      { node: back, sx: 200, sy: 200, depth: 310, visible: true },
      { node: front, sx: 202, sy: 200, depth: 180, visible: true },
      { node: beside, sx: 210, sy: 200, depth: 180, visible: true },
      { node: hidden, sx: 200, sy: 200, depth: 50, visible: false },
    ];

    // Overlapping front vs back -> front wins despite back being exact (200,200)
    assert.equal(pickNode3D(200, 200, projected, 14), front);
    // Closer to beside at identical depth -> beside wins
    assert.equal(pickNode3D(209, 200, projected, 14), beside);
    // Outside hitRadiusPx -> null
    assert.equal(pickNode3D(260, 260, projected, 14), null);
  });

  it("pickEdge3D selects closest interactive edge within hitRadiusPx and ignores non-interactive edges", () => {
    const dupEdge = { id: "e:dup", kind: "duplicate" };
    const epEdge = { id: "e:ep", kind: "episode_thread" };
    const ignored = { id: "e:bg", kind: "entity_fact" };

    const edges = [
      { edge: ignored, x0: 100, y0: 100, x1: 200, y1: 100, depth: 100, interactive: false },
      { edge: dupEdge, x0: 100, y0: 102, x1: 200, y1: 102, depth: 200, interactive: true },
      { edge: epEdge, x0: 100, y0: 130, x1: 200, y1: 130, depth: 150, interactive: true },
    ];

    assert.equal(pickEdge3D(150, 100, edges, 9), dupEdge);
    assert.equal(pickEdge3D(150, 134, edges, 9), epEdge);
    assert.equal(pickEdge3D(150, 170, edges, 9), null);
  });
});

/* ---------- 4. Constellation3DView Headless & Mock WebGL2 Lifecycle Tests ---------- */

describe("3D entity magnitude and binary plasma", () => {
  it("tracks the number of facts rather than document links, with a bounded luminous spread", () => {
    const magnitude = n => entityMagnitude({ degree: 500, meta: { fact_count: n } });
    assert.equal(magnitude(0), 0);
    assert.ok(magnitude(1) < magnitude(10) && magnitude(10) < magnitude(31));
    assert.ok(magnitude(31) < magnitude(98) && magnitude(98) < magnitude(175));
    assert.equal(magnitude(100000), 1);
    assert.equal(entityMagnitude({ meta: { fact_ids: [1, 2] } }), magnitude(2));
    const graph = buildSampleGraph();
    graph.adjacency.get("entity:gpu").add("knowledge:doc1");
    assert.equal(entityMagnitude(graph.nodeById.get("entity:gpu"), graph), magnitude(2));
  });

  it("keeps the pair compact at rest and eclipses in depth order from either side", () => {
    const graph = buildSampleGraph();
    const gl = createMockWebGL2Context();
    const view = new Constellation3DView(createMockCanvas(gl), createMockCanvas(), graph);
    try {
      assert.ok(view.activate());
      const cam = view.camera;
      cam.target = [0, 0, 0];
      const f = 380 / Math.tan(cam.fovDeg * Math.PI / 360);
      const pose = () => view._projectCores(cam.getViewProjMatrix(1280 / 760), cam.getBasisVectors(), f, 86);
      const gap = ({ gold, violet }) => Math.hypot(gold.sx - violet.sx, gold.sy - violet.sy) /
        (gold.radiusPx + violet.radiusPx);
      const { core } = graph.galaxyState;
      core.baseAngle = -0.42;
      const triangles = [];
      let disk;
      gl.uniform3f = (loc, x, y, kind) => {
        if (loc.name === "uCenter") disk = kind;
      };
      gl.drawArrays = (mode, start, count) => {
        if (mode === gl.TRIANGLES) triangles.push([disk, start, count]);
      };
      for (const d of [58, 270, 480]) {
        cam.distance = d;
        cam.pitch = 0.56;
        cam.yaw = 0.37;
        view._clockSec = 0;
        const initial = pose();
        assert.ok(gap(initial) > 1.22 && gap(initial) < 1.6);
        for (const p of [initial.gold, initial.violet]) {
          assert.equal(pickNode3D(p.sx, p.sy, [initial.gold, initial.violet]), p.node);
        }
        cam.pitch = 0;
        const angle = Math.atan2(initial.violet.pos.y, initial.violet.pos.x);
        for (const sign of [-1, 1]) {
          cam.yaw = angle + sign * Math.PI / 2;
          const pair = pose();
          const { gold, violet, front } = pair;
          const rear = front === gold ? violet : gold;
          assert.ok(gap(pair) < 0.001 && rear.occluded && front.depth < rear.depth);
          assert.equal(front, sign === 1 ? violet : gold);
          assert.ok(Number.isFinite(pair.axis));
          for (const list of [[gold, violet], [violet, gold]]) {
            assert.equal(pickNode3D(rear.sx, rear.sy, list), front.node);
          }
          triangles.length = 0;
          view._renderFrame();
          const kind = front === gold ? 0 : 1;
          assert.deepEqual(triangles.slice(-2), [[1 - kind, 0, 6], [kind, 0, 6]]);
        }
        const gaps = [];
        for (let i = 0; i < 32; i++) {
          view._clockSec = i / 32 * Math.PI * 2 / core.omega;
          gaps.push(gap(pose()));
        }
        assert.ok(Math.min(...gaps) < 0.001 && Math.max(...gaps) > 1.4 && Math.max(...gaps) < 1.6);
      }
    } finally {
      view.destroy();
    }
  });

  it("selects the near disk throughout an eclipse and leaves the far crescent clickable", () => {
    const near = { id: "near", sx: 55, sy: 50, depth: 80, radiusPx: 12, isCore: true };
    const far = { id: "far", sx: 64, sy: 50, depth: 90, radiusPx: 11, isCore: true, occluded: true };
    for (const list of [[near, far], [far, near]]) {
      assert.equal(pickNode3D(64, 50, list), near);
      assert.equal(pickNode3D(72, 50, list), far);
      assert.equal(pickNode3D(78, 50, list), null);
    }
  });

  it("keeps orbit, textures and picking live with hidden names without waking the star map, including through an eclipse", () => {
    const oldRaf = globalThis.requestAnimationFrame, oldCancel = globalThis.cancelAnimationFrame;
    const queue = new Map();
    let seq = 0;
    globalThis.requestAnimationFrame = cb => { queue.set(++seq, cb); return seq; };
    globalThis.cancelAnimationFrame = id => queue.delete(id);
    const graph = buildSampleGraph();
    graph.xrayMode = false;
    graph._coreLayer = new BinaryCoreLayer(createMockCanvas());
    graph.externalRendererActive = true;
    const gl = createMockWebGL2Context(), disks = createMockWebGL2Context();
    const canvas = createMockCanvas(gl);
    canvas.ownerDocument.createElement = () => createMockCanvas(disks);
    const overlay = createMockCanvas();
    let clears = 0, labels = 0, time;
    overlay.getContext("2d").clearRect = () => clears++;
    graph._coreLayer.ctx.fillText = () => labels++;
    disks.uniform1f = (loc, t) => { if (loc.name === "uTime") time = t; };
    const view = new Constellation3DView(canvas, overlay, graph);
    try {
      assert.ok(view.activate());
      const orbit = view._orbit;
      const settle = () => {
        view._cancelFrame();
        view._ambientRemainingMs = 0;
        view._tick(performance.now());
        assert.ok(view._idleSleeping && graph._coreLayer.visible);
      };
      const advance = (ms = 40) => {
        assert.equal(queue.size, 1);
        const cb = queue.get(orbit.raf);
        queue.delete(orbit.raf);
        cb(orbit.last + ms);
      };
      settle();
      assert.ok(graph._coreLayer.width < 300);
      const { drawArrays, bufferData } = gl._calls;
      const initialTime = time, initialSky = view._skySec;
      const initialClears = clears;
      const initial = view._projectedNodes[0];
      const star = view._projectedNodes[2];
      const project = view.camera.projectPoint.bind(view.camera);
      let projected = 0;
      view.camera.projectPoint = (...args) => { projected++; return project(...args); };
      advance(16);
      assert.equal(time, initialTime);
      for (let i = 0; i < 125; i++) advance();
      assert.ok(Math.abs(time - initialTime - 5) < 1e-5);
      assert.equal(projected, 250);
      assert.equal(view._skySec, initialSky);
      assert.equal(clears, initialClears);
      assert.equal(labels, 0);
      assert.equal(gl._calls.drawArrays, drawArrays);
      assert.equal(gl._calls.bufferData, bufferData);
      assert.equal(disks._calls.bufferData, 1);
      assert.equal(view._projectedNodes[2], star);
      const moved = view._projectedNodes[0];
      assert.ok(Math.hypot(moved.sx - initial.sx, moved.sy - initial.sy) > 4);
      assert.equal(pickNode3D(moved.sx, moved.sy, view._projectedNodes), moved.node);
      assert.equal(orbit.frame.projections.get(moved.node.id), moved);

      // Align both centers exactly. With no light bridge left to animate,
      // an orbit driven by bridge visibility would never emerge again.
      const p = orbit.frame.projections.get(graph.galaxyState.core.hakimiNode.id);
      view.camera.pitch = view.camera._goalPitch = 0;
      view.camera.yaw = view.camera._goalYaw = Math.atan2(p.pos.y, p.pos.x) + Math.PI / 2;
      view.camera.target = [0, 0, 0];
      view.camera._goalTarget = [0, 0, 0];
      view._renderFrame();
      assert.ok(view._projectedNodes.some(q => q.occluded));
      for (let i = 0; i < 120; i++) advance();
      assert.ok(!view._projectedNodes.some(q => q.occluded));

      graph.physicsPaused = true;
      const stopped = time;
      advance();
      assert.equal(time, stopped);
      assert.equal(queue.size, 0);
      graph.physicsPaused = false;
      graph.reducedMotion = true;
      settle();
      assert.equal(queue.size, 0);
      assert.equal(time, stopped);
      graph.reducedMotion = false;
      settle();
      advance();
      assert.ok(time > stopped);
      view._docHidden = true;
      advance();
      assert.equal(queue.size, 0);
      view._docHidden = false;
      settle();
      view.setSuspended(true);
      assert.equal(queue.size, 0);
      view.setSuspended(false);
      settle();
      view.deactivate();
      assert.equal(queue.size, 0);
      assert.equal(graph._coreLayer.visible, false);
      assert.equal(orbit.frame, null);
    } finally {
      view.destroy();
      globalThis.requestAnimationFrame = oldRaf;
      globalThis.cancelAnimationFrame = oldCancel;
    }
  });

  it("tracks moving search and focus endpoints without duplicating their hit segments", () => {
    const graph = buildSampleGraph();
    const edge = { id: "bound", source: "entity:boiser", target: "fact:a", kind: "episode_thread" };
    graph.edges.push(edge);
    graph._coreLayer = new BinaryCoreLayer(createMockCanvas());
    graph.externalRendererActive = true;
    const canvas = createMockCanvas(createMockWebGL2Context());
    canvas.ownerDocument.createElement = () => createMockCanvas(createMockWebGL2Context());
    const view = new Constellation3DView(canvas, createMockCanvas(), graph);
    try {
      assert.ok(view.activate());
      const segments = () => view._projectedEdges.filter(e => e.edge === edge);
      view._renderFrame();
      assert.equal(segments().length, 0);
      graph.searchPathEdges.add(edge.id);
      view.syncFromGraph({ reason: "search" });
      view._renderFrame();
      const advance = () => {
        view._clockSec += 0.1;
        view._renderOrbit(view._orbit.frame);
        return view._orbit.frame.projections.get(edge.source);
      };
      const start = segments()[0].x0;
      for (let i = 0; i < 30; i++) {
        const origin = advance();
        assert.equal(segments().length, 1);
        assert.equal(segments()[0].x0, origin.sx);
        assert.equal(segments()[0].y0, origin.sy);
      }
      assert.notEqual(segments()[0].x0, start);
      graph.searchPathEdges.clear();
      graph.selectedId = edge.source;
      view.syncFromGraph({ reason: "select" });
      view._renderFrame();
      for (let i = 0; i < 30; i++) {
        const origin = advance();
        const hits = segments();
        assert.equal(hits.length, 12);
        const first = hits[0];
        const radius = Math.hypot(first.x0 - origin.sx, first.y0 - origin.sy);
        assert.ok(Math.abs(radius - origin.radiusPx * 1.13) < 1e-5);
      }
      assert.equal(view._projectedEdges.filter(e => e.edge.kind === "duplicate").length, 6);
    } finally {
      view.destroy();
    }
  });

  it("falls back to the main canvas if the browser evicts the orbit context", () => {
    const graph = buildSampleGraph();
    graph._coreLayer = new BinaryCoreLayer(createMockCanvas());
    graph.externalRendererActive = true;
    const gl = createMockWebGL2Context(), diskGl = createMockWebGL2Context();
    const canvas = createMockCanvas(gl);
    canvas.ownerDocument.createElement = () => createMockCanvas(diskGl);
    const view = new Constellation3DView(canvas, createMockCanvas(), graph);
    try {
      assert.ok(view.activate());
      view._renderFrame();
      assert.equal(view._orbit.gl, diskGl);
      diskGl._lost = true;
      view._orbit.tile.dispatch("webglcontextlost");
      assert.equal(view._orbit.gl, gl);
      assert.equal(view._orbit.tile, null);
      assert.ok(view.isActive() && !view._contextLost);
      const count = gl._calls.drawArrays;
      view._renderFrame();
      assert.equal(gl._calls.drawArrays - count, view.getStats().drawCalls);
      assert.equal(view._projectedNodes.filter(p => p.isCore).length, 2);
    } finally {
      view.destroy();
    }
  });
});

describe("3D focus streams", () => {
  const bounds = { left: 0, right: 672, top: 0, bottom: 500 };
  const origin = { node: { id: "hub", kind: "core_boiser" }, sx: 330, sy: 248,
    visible: true, radiusPx: 14, isCore: true, depth: 220 };
  function denseCore() {
    const projected = new Map([["hub", { ...origin }]]);
    const links = Array.from({ length: 262 }, (_, i) => {
      const a = i * 2 * Math.PI / 262;
      const peer = "p" + i;
      projected.set(peer, { node: { id: peer, kind: "fact", heat: i % 7 },
        sx: origin.sx + 142 * Math.cos(a), sy: origin.sy + 142 * Math.sin(a),
        radiusPx: 3, visible: true, depth: 180 });
      return { peer, seed: i / 262, edge: { id: "e" + i, kind: i % 10 ? "core_affinity" : "has_entity" } };
    });
    return { links, projected };
  }

  it("allows more translucent strands only on black holes and scales with the available sky", () => {
    assert.equal(streamLimit(false, true, bounds), 10);
    assert.equal(streamLimit(true, true, { left: 0, top: 0, right: 670, bottom: 555 }), 44);
    assert.equal(streamLimit(true, true, { left: 0, top: 0, right: 346, bottom: 222 }), 20);
    assert.equal(streamLimit(true, true, { ...bounds, right: 4000, bottom: 2500 }), 60);
    assert.equal(streamLimit(true, false, bounds), 8);
  });

  it("caps a dense fan, prefers direct connections and excludes hidden or off-screen endpoints", () => {
    const { links, projected } = denseCore();
    projected.get("p100").visible = false;
    projected.get("p120").sx = 1000;
    const kept = chooseStreams(links, origin, projected, bounds, 10);
    assert.equal(kept.length, 10);
    assert.ok(kept.every(k => k.edge.kind === "has_entity" && k.peer !== "p100" && k.peer !== "p120"));
    assert.deepEqual(chooseStreams([...links].reverse(), origin, projected, bounds, 10), kept);
    links[1].search = true;
    assert.equal(chooseStreams(links, origin, projected, bounds, 4)[0], links[1]);
    assert.equal(links.length, 262);
  });

  it("bends opposite paths at the two horizons and clips short spans", () => {
    const p = { sx: 485, sy: origin.sy, radiusPx: 3 };
    const amber = streamCurve(origin, p, 1, 0.5);
    const violet = streamCurve(origin, p, -1, 0.5);
    assert.ok(amber.cy > origin.sy && violet.cy < origin.sy);
    assert.ok(Math.hypot(amber.x - origin.sx, amber.y - origin.sy) > origin.radiusPx);
    assert.ok(amber.ex < p.sx);
    assert.equal(streamCurve(origin, origin, 1, 0.5), null);
  });

  it("stages a single wave, keeps its endpoints stable and restores the set after a list preview", () => {
    const { links, projected } = denseCore();
    const waves = new FocusStreams();
    const view = { graph: {}, _theme: "dark", _pointer: {}, _visibleCoreNodes: [origin.node],
      width: 672, height: 500, _screenShift: { x: 0, y: 0, targetX: 0, targetY: 0 } };
    const ctx = createMockCanvas().getContext("2d");
    let curves = 0;
    let peak = 0;
    ctx.stroke = () => { peak = Math.max(peak, ctx.globalAlpha); };
    ctx.quadraticCurveTo = () => curves++;
    const draw = (t, rect = bounds) => {
      curves = 0;
      peak = 0;
      view._effectSec = t;
      waves.draw(ctx, projected, [], rect, view);
      return curves;
    };
    waves.set("hub", true, links, 0, links);
    assert.equal(draw(0), 0);
    const early = draw(0.15);
    assert.ok(early > 0 && early < 41);
    const initial = waves.paths.slice();
    assert.equal(initial.length, 41);
    projected.get("hub").sy += 17;
    draw(0.65);
    assert.deepEqual(waves.paths, initial);
    assert.equal(draw(1.8), 41);
    assert.ok(peak <= 0.5 && peak > 0.3);
    const hidden = links.find(link => !initial.includes(link));
    view._neighborId = hidden.peer;
    draw(2);
    assert.equal(waves.paths.length, 41);
    assert.ok(waves.paths.includes(hidden));
    assert.equal(peak, 1, "the individually traced link is still fully visible");
    view._neighborId = null;
    draw(2.1);
    assert.deepEqual(waves.paths, initial);
    waves.set(null, false, [], 2.15, links);
    assert.equal(draw(2.25), 41, "old arcs retract instead of disappearing in a single frame");
    assert.equal(waves.drawn, 0, "decorative remnants are not counted as interactive links");
    assert.equal(draw(2.4), 0);
    assert.equal(waves.outgoing, null);
    view.graph.reducedMotion = true;
    waves.set("hub", false, links, 3, links);
    assert.equal(draw(3), 8);
    view.graph.reducedMotion = false;
    view.graph.physicsPaused = true;
    waves.set("hub", true, links, 4, links);
    assert.equal(draw(4, { ...bounds, left: 160, right: 500 }), 29);
    assert.equal(waves.links.length, 262);
    waves.set(null, false, [], 5, links);
    assert.equal(draw(5), 0, "pause suppresses closing motion too");
  });
});

describe("Constellation3DView lifecycle, shaders, Z-morph, interactions & 0-FPS idle sleep", () => {
  it("returns false cleanly in headless Node when WebGL2 is unavailable", () => {
    assert.equal(isWebGL2Supported(), false);
    const noGlCanvas = createMockCanvas(null);
    assert.equal(isWebGL2Supported(noGlCanvas), false);

    const view = new Constellation3DView(noGlCanvas, null, buildSampleGraph());
    assert.equal(view.activate(), false);
    assert.equal(view.isActive(), false);
    assert.equal(view.getStats().webgl2, false);
    view.destroy();
  });

  it("fits on resize until a manual gesture and tracks a clicked cluster through the full-tier upgrade", () => {
    const graph = buildSampleGraph();
    graph.reducedMotion = true;
    const gl = createMockWebGL2Context();
    const canvas = createMockCanvas(gl);
    const view = new Constellation3DView(canvas, createMockCanvas(), graph);
    try {
      assert.ok(view.activate());
      const widePitch = view.camera.pitch;
      const initialUploads = gl._calls.bufferData;
      graph.viewportInsets = { left: 16, right: 16, top: 128, bottom: 123 };
      view.syncFromGraph({ reason: "viewport_insets" });
      canvas.getBoundingClientRect = () => ({ width: 390, height: 844 });
      view.resize();
      assert.ok(view.camera.pitch > widePitch);
      assert.equal(gl._calls.bufferData, initialUploads);
      let zoom;
      graph.callbacks.onZoomChange = z => { zoom = z; };
      const cluster = view._nebulaByKey.get("t0");
      view._flyToCluster(cluster);
      assert.ok(zoom > 1.22);
      assert.deepEqual(view.camera._goalTarget, [cluster.x, cluster.y, cluster.z]);
      graph.nodeById.get("fact:a").nebulaTopic = "t1";
      view.syncFromGraph({ reason: "data" });
      const updated = view._nebulaByKey.get("t0");
      assert.notEqual(cluster.memberCount, updated.memberCount);
      assert.deepEqual(view.camera._goalTarget, [updated.x, updated.y, updated.z]);
      assert.equal(view.camera.getEquivalentZoom(), zoom);
      view.zoomBy(1.2);
      const manual = view.camera._goalDist;
      canvas.getBoundingClientRect = () => ({ width: 1280, height: 760 });
      view.resize();
      view.syncFromGraph({ reason: "viewport_insets" });
      assert.equal(view.camera._goalDist, manual);
      view.fitToView();
      assert.equal(view.camera.getEquivalentZoom(), 1);
      assert.equal(view.camera.pitch, widePitch);
    } finally {
      view.destroy();
    }
  });

  it("limits cluster labels and glow to visible members during filtering and historical playback", () => {
    const graph = buildSampleGraph();
    const view = new Constellation3DView(null, null, graph);
    graph.galaxyState.nebulae[0].terms = ["未来关键词"];
    graph.nodeById.get("fact:a").tags = ["未来记忆"];
    graph.nodeById.get("fact:fallback").tags = ["历史内容"];
    graph.asOfTs = graph.timeRange.min_ts;
    graph.isNodeVisible = n => n.nebulaTopic === "t0";
    graph.getNodeTemporalState = n => ({ activeAtTime: n.id !== "fact:a" });
    view.syncFromGraph();
    assert.equal(view._nebulae3D.length, 1);
    const [neb] = view._nebulae3D;
    assert.equal(neb.memberCount, 3);
    assert.equal(neb.name, "历史内容");
    assert.equal(neb.keywords, "");
    assert.equal(graph.galaxyState.nebulae[0].name, "WebGL 渲染");
    graph.isNodeVisible = n => n.id === "fact:fallback";
    view.syncFromGraph();
    assert.ok(view._nebulae3D[0].radius < neb.radius);
    graph.isNodeVisible = () => false;
    view.syncFromGraph();
    assert.deepEqual(view._nebulae3D, []);
    view.destroy();
  });

  it("hides even short interactive edges across all 3D modes and clears their targets after focus", () => {
    const graph = buildSampleGraph();
    graph.xrayMode = false;
    const edge = graph.edges[0];
    edge.meta = { conversation_key: "abc" };
    const view = new Constellation3DView(createMockCanvas(createMockWebGL2Context()), createMockCanvas(), graph);
    try {
      assert.ok(view.activate());
      const draw = () => {
        view._uploadEdgeBuffer();
        view._renderFrame();
      };
      const quiet = () => {
        assert.equal(view._edgeVertCount, 0);
        assert.deepEqual(view._pickableEdges, []);
        assert.deepEqual(view._projectedEdges, []);
        assert.equal(view._streams.drawn, 0);
        assert.equal(view._streams.highlights.length, 0);
        assert.equal(view.getStats().edgeCount, graph.edges.length);
      };
      for (const mode of ["semantic", "timeline", "layers"]) {
        view.setZMode(mode);
        draw();
        quiet();
        view._setHovered(graph.nodeById.get(edge.source), null, 0, 0, 0, 0);
        draw();
        assert.ok(view._streams.links.length);
        assert.ok(view._streams.links.every(link => link.edge.source === edge.source || link.edge.target === edge.source));
        assert.equal(view._edgeVertCount, 0);
        view._setHovered(null, null, 0, 0, 0, 0);
        draw();
        quiet();
        graph.searchHits.set(edge.source, { rank: 1 });
        graph.traceLight = { links: new Map([[edge.id, {}]]) };
        draw();
        assert.equal(view._edgeVertCount, 2);
        assert.equal(view._pickableEdges[0].edge, edge);
        graph.searchHits.clear();
        draw();
        quiet();
      }
    } finally {
      view.destroy();
    }
  });

  it("only restores focused or searched spokes and limits X-ray to duplicate arches", () => {
    const graph = buildSampleGraph();
    graph.xrayMode = false;
    const edge = graph.edges.find(e => e.kind === "knowledge_memory");
    edge.meta = { conversation_key: "abc" };
    const gl = createMockWebGL2Context();
    const view = new Constellation3DView(createMockCanvas(gl), createMockCanvas(), graph);
    try {
      assert.ok(view.activate());
      const hasSpoke = () => {
        view._renderFrame();
        return view._projectedEdges.some(p => p.edge === edge);
      };
      assert.equal(hasSpoke(), false);
      assert.equal(view.getStats().edgeCount, graph.edges.length);
      graph.selectedId = edge.source;
      view.syncFromGraph({ reason: "select" });
      assert.equal(hasSpoke(), true);
      graph.selectedId = null;
      graph.searchPathEdges.add(edge.id);
      view.syncFromGraph({ reason: "search" });
      assert.equal(hasSpoke(), true);
      graph.searchPathEdges.clear();
      view.syncFromGraph({ reason: "search_clear" });
      assert.equal(hasSpoke(), false);
      graph.xrayMode = true;
      view.syncFromGraph({ reason: "xray_mode" });
      assert.equal(hasSpoke(), false);
      assert.equal(view._projectedEdges.length, 6);
      assert.ok(view._projectedEdges.every(hit => hit.edge.kind === "duplicate"));
    } finally {
      view.destroy();
    }
  });

  it("compiles all 5 GLSL programs, avoids VBO churn on orbit, morphs Z-modes, triggers onZoomChange, sleeps at 0-FPS, and destroys cleanly", () => {
    const origRaf = globalThis.requestAnimationFrame;
    const origCancelRaf = globalThis.cancelAnimationFrame;
    let rafSeq = 1;
    const rafQueue = new Map();

    globalThis.requestAnimationFrame = (cb) => {
      const id = rafSeq++;
      rafQueue.set(id, cb);
      return id;
    };
    globalThis.cancelAnimationFrame = (id) => {
      rafQueue.delete(id);
    };

    const flushFrame = (ts) => {
      const entries = [...rafQueue.entries()];
      rafQueue.clear();
      for (const [, cb] of entries) cb(ts);
      return entries.length;
    };

    try {
      const gl = createMockWebGL2Context();
      const canvas3d = createMockCanvas(gl, { width: 1280, height: 760 });
      const overlay = createMockCanvas(null, { width: 1280, height: 760 });
      const graph = buildSampleGraph();

      let lastZoom = null;
      let lastSelected = undefined;
      let lastHovered = undefined;
      let lastEdgeClick = null;
      graph.callbacks = {
        onZoomChange: (z) => { lastZoom = z; },
        onNodeSelect: (n) => { lastSelected = n; },
        onHover: (n) => { lastHovered = n; },
        onEdgeClick: (e) => { lastEdgeClick = e; },
      };

      assert.equal(isWebGL2Supported(canvas3d), true);

      const view = new Constellation3DView(canvas3d, overlay, graph);
      assert.equal(view.activate(), true);
      assert.equal(view.isActive(), true);

      // 5 shader programs (bgStar, line, nebula, star, core) = 10 shaders + 5 links
      assert.equal(gl._calls.createShader, 10);
      assert.equal(gl._calls.compileShader, 10);
      assert.equal(gl._calls.linkProgram, 5);
      assert.ok(gl._calls.createBuffer >= 6);

      // Render first frame
      let clock = 1000;
      assert.ok(flushFrame(clock) > 0);
      const stats1 = view.getStats();
      assert.equal(stats1.active, true);
      assert.equal(stats1.webgl2, true);
      assert.equal(stats1.zMode, "semantic");
      assert.equal(stats1.nodeCount, graph.nodes.length);
      assert.equal(stats1.edgeCount, graph.edges.length);
      assert.equal(stats1.nebulaCount, 2);
      assert.ok(stats1.drawCalls >= 5, `expected >= 5 batched draw calls, got ${stats1.drawCalls}`);
      assert.equal(stats1.idleSleeping, false);

      // Pure camera orbit must cause ZERO VBO bufferData uploads
      const uploadsBeforeOrbit = gl._calls.bufferData;
      view.camera.orbit(42, -18);
      for (let i = 0; i < 8; i += 1) {
        clock += 16;
        flushFrame(clock);
      }
      assert.equal(
        gl._calls.bufferData,
        uploadsBeforeOrbit,
        "pure camera orbit must incur zero VBO bufferData churn"
      );

      // Theme switching updates exact clear colors (#f4efe1 paper / #050814 dark)
      view.setTheme("light");
      clock += 16;
      flushFrame(clock);
      assert.ok(Math.abs(gl._calls.clearColor[0] - 0xf4 / 255) < 1e-4);
      assert.ok(Math.abs(gl._calls.clearColor[1] - 0xef / 255) < 1e-4);
      assert.ok(Math.abs(gl._calls.clearColor[2] - 0xe1 / 255) < 1e-4);

      view.setTheme("dark");
      clock += 16;
      flushFrame(clock);
      assert.ok(Math.abs(gl._calls.clearColor[0] - 0x05 / 255) < 1e-4);
      assert.ok(Math.abs(gl._calls.clearColor[1] - 0x08 / 255) < 1e-4);
      assert.ok(Math.abs(gl._calls.clearColor[2] - 0x14 / 255) < 1e-4);

      // Z-mode switch launches 480ms morph and settles to target layer Z
      assert.equal(view.setZMode("invalid_mode"), false);
      assert.equal(view.setZMode("layers"), true);
      assert.equal(view.getZMode(), "layers");
      for (let i = 0; i < 36; i += 1) {
        clock += 16;
        flushFrame(clock);
      }
      assert.ok(view._currentCoords.get("notebook:1").z >= LAYER_Z_SPAN - 3);
      assert.ok(view._currentCoords.get("event:1").z <= -LAYER_Z_SPAN + 3);

      // Zoom in past 1.22 triggers onZoomChange for tier=galaxy -> tier=full upgrade
      view.zoomBy(1.45);
      assert.ok(lastZoom !== null && lastZoom >= 1.22, `expected onZoomChange >= 1.22, got ${lastZoom}`);

      // Fly-to node and let camera settle cleanly onto fact:a
      assert.equal(view.flyToNode("fact:a"), true);
      assert.equal(view.flyToNode("nonexistent:id"), false);
      for (let i = 0; i < 60; i += 1) {
        clock += 16;
        flushFrame(clock);
      }

      // Interactive pointer hover & click on projected star (now stationary!)
      // Pick an isolated star (fact:b is well-separated from fact:a / entity:gpu)
      const targetProj = view._projectedNodes.find(
        (p) => p.node.id === "fact:b" && p.visible && p.sx >= 0 && p.sx <= 1280 && p.sy >= 0 && p.sy <= 760
      ) || view._projectedNodes.find(
        (p) => p.node.id === "fact:a" && p.visible
      );
      assert.ok(targetProj, "target star should be projected and visible");
      const targetId = targetProj.node.id;
      view._handlePointerMove({ clientX: targetProj.sx, clientY: targetProj.sy, target: canvas3d });
      clock += 16;
      flushFrame(clock); // flush rAF-throttled hover pick
      assert.equal(lastHovered?.id, targetId);

      canvas3d.dispatch("pointerdown", { button: 0, pointerId: 1, clientX: targetProj.sx, clientY: targetProj.sy });
      view._handlePointerUp({ button: 0, pointerId: 1, clientX: targetProj.sx, clientY: targetProj.sy });
      assert.equal(graph.selectedId, targetId);
      assert.equal(lastSelected?.id, targetId);

      // Double-click star flies camera target toward that star's 3D position
      const goalBeforeDbl = [...view.camera._goalTarget];
      const dblTargetProj = view._projectedNodes.find(
        (p) => p.node.id !== targetId && p.visible && p.sx >= 0 && p.sx <= 1280 && p.sy >= 0 && p.sy <= 760
      );
      if (dblTargetProj) {
        const picked = pickNode3D(dblTargetProj.sx, dblTargetProj.sy, view._projectedNodes, 16);
        assert.ok(picked);
        canvas3d.dispatch("dblclick", { clientX: dblTargetProj.sx, clientY: dblTargetProj.sy });
        const ptPick = view._currentCoords.get(picked.id);
        assert.ok(Math.abs(view.camera._goalTarget[0] - ptPick.x) < 1e-4);
        assert.ok(Math.abs(view.camera._goalTarget[1] - ptPick.y) < 1e-4);
        assert.ok(Math.abs(view.camera._goalTarget[2] - ptPick.z) < 1e-4);
        assert.notDeepEqual(view.camera._goalTarget, goalBeforeDbl);
      }

      // Right-click contextmenu prevented & right-drag pans camera smoothly
      let ctxPrevented = false;
      canvas3d.dispatch("contextmenu", { preventDefault() { ctxPrevented = true; } });
      assert.equal(ctxPrevented, true);

      // Empty sky click clears selection
      canvas3d.dispatch("pointerdown", { button: 0, pointerId: 2, clientX: 8, clientY: 8 });
      view._handlePointerUp({ button: 0, pointerId: 2, clientX: 8, clientY: 8 });
      assert.equal(graph.selectedId, null);
      assert.equal(lastSelected, null);

      // Interactive duplicate edge click triggers onEdgeClick
      const dupProj = view._projectedEdges.find((e) => e.edge.kind === "duplicate");
      assert.ok(dupProj, "duplicate edge should be in interactive projected edges");
      const midEx = (dupProj.x0 + dupProj.x1) * 0.5;
      const midEy = (dupProj.y0 + dupProj.y1) * 0.5;
      if (!pickNode3D(midEx, midEy, view._projectedNodes, 14)) {
        canvas3d.dispatch("pointerdown", { button: 0, pointerId: 3, clientX: midEx, clientY: midEy });
        view._handlePointerUp({ button: 0, pointerId: 3, clientX: midEx, clientY: midEy });
        assert.equal(lastEdgeClick?.id, "e:dup:a:b");
      }

      // Switch to timeline Z-mode and verify chronological ordering morph settles
      assert.equal(view.setZMode("timeline"), true);
      assert.equal(view.getZMode(), "timeline");
      for (let i = 0; i < 36; i += 1) {
        clock += 16;
        flushFrame(clock);
      }
      assert.ok(view._currentCoords.get("fact:b").z < view._currentCoords.get("fact:a").z);

      // Suspend stops rAF immediately, unsuspend wakes cleanly
      view.setSuspended(true);
      assert.equal(rafQueue.size, 0);
      assert.equal(view.getStats().idleSleeping, true);
      view.setSuspended(false);
      assert.ok(rafQueue.size > 0);

      // Strict 0-FPS idle sleep: once camera & morph settle and 1800ms elapses, rAF stops completely
      for (let i = 0; i < 200 && rafQueue.size > 0; i += 1) {
        clock += 20;
        flushFrame(clock);
      }
      assert.equal(rafQueue.size, 0, "rAF loop must halt completely in 0-FPS idle sleep");
      assert.equal(view.getStats().idleSleeping, true);

      // wakeAmbient wakes from idle sleep
      view.wakeAmbient(200);
      assert.equal(view.getStats().idleSleeping, false);
      assert.ok(rafQueue.size > 0);

      // WebGL context lost / restored recovery without throwing
      let prevented = false;
      canvas3d.dispatch("webglcontextlost", { preventDefault() { prevented = true; } });
      assert.equal(prevented, true);
      assert.equal(view.getStats().idleSleeping, true);
      canvas3d.dispatch("webglcontextrestored", {});
      assert.ok(rafQueue.size > 0);

      // syncFromGraph + destroy cleans up all GL resources and listeners
      view.syncFromGraph({ refit: true, reason: "test" });
      view.destroy();
      assert.equal(view.isActive(), false);
      assert.equal(rafQueue.size, 0);
      assert.ok(gl._calls.deleteProgram >= 5);
      assert.ok(gl._calls.deleteBuffer >= 6);
    } finally {
      globalThis.requestAnimationFrame = origRaf;
      globalThis.cancelAnimationFrame = origCancelRaf;
    }
  });

  it("GLSL ES 3.00 shaders avoid undefined pow(negative, y) and unguarded atan(0, 0)", () => {
    const src = readFileSync(
      new URL("../src/hakimi_memory/inspector_ui/constellation_3d.js", import.meta.url),
      "utf8"
    );
    const shaderBlocks = [...src.matchAll(/`(#version 300 es[\s\S]*?)`/g)].map((m) => m[1]);
    assert.equal(shaderBlocks.length, 10, "expected 10 GLSL 300 es shader strings (5 VS + 5 FS)");

    for (const sh of shaderBlocks) {
      assert.ok(sh.startsWith("#version 300 es\nprecision highp float;"), "shader must start with #version 300 es + precision");
      assert.equal(/\bpow\s*\(/.test(sh), false, "avoid GLSL ES 3.00 pow() NaN traps on negative bases");
      assert.equal(/\bgl_FragColor\b|\battribute\b|\bvarying\b|\btexture2D\b/.test(sh), false, "no legacy WebGL1 GLSL syntax");
      for (const m of sh.matchAll(/atan\s*\([^)]+\)/g)) {
        const before = sh.slice(Math.max(0, m.index - 24), m.index);
        assert.ok(before.includes("> 1e-4 ?"), `atan() call must guard against (0,0): ${before}${m[0]}`);
      }
    }
  });

  it("projects 6-segment arched Bezier duplicate edges, clears stale 2D clipPath, handles dormant context lost, and resolves Topics nebula keys", () => {
    const origRaf = globalThis.requestAnimationFrame;
    const origCancelRaf = globalThis.cancelAnimationFrame;
    const rafQueue = new Map();
    let rafSeq = 1;
    globalThis.requestAnimationFrame = (cb) => {
      const id = rafSeq++;
      rafQueue.set(id, cb);
      return id;
    };
    globalThis.cancelAnimationFrame = (id) => { rafQueue.delete(id); };
    const flushFrame = (ts) => {
      const entries = [...rafQueue.entries()];
      rafQueue.clear();
      for (const [, cb] of entries) cb(ts);
    };

    try {
      const gl = createMockWebGL2Context();
      const canvas3d = createMockCanvas(gl, { width: 1280, height: 760 });
      const overlay = createMockCanvas(null, { width: 1280, height: 760 });
      overlay.style.clipPath = "inset(120px 120px 120px 120px)";

      const graph = buildSampleGraph();
      let clickedEdge = null;
      graph.callbacks = { onEdgeClick: (e) => { clickedEdge = e; } };

      const view = new Constellation3DView(canvas3d, overlay, graph);
      assert.equal(view.activate(), true);
      // Stale 2D clipPath cleared on activate()
      assert.equal(overlay.style.clipPath, "");

      // Stale clipPath also cleared on resize() while active
      overlay.style.clipPath = "inset(40px 40px 40px 40px)";
      view.resize();
      assert.equal(overlay.style.clipPath, "");

      flushFrame(1000);

      // Duplicate edge must project 6 curved Bezier arch segments, rising above the straight chord
      const dupSegs = view._projectedEdges.filter((e) => e.edge.id === "e:dup:a:b");
      assert.equal(dupSegs.length, 6, "duplicate arch must project 6 pickable Bezier segments");

      const pA = view._projectedNodes.find((p) => p.node.id === "fact:a");
      const pB = view._projectedNodes.find((p) => p.node.id === "fact:b");
      const chordMidY = (pA.sy + pB.sy) * 0.5;
      const apex = dupSegs[2]; // end of segment 3 (t = 0.5) is exact arch apex (x1, y1)
      assert.ok(Math.abs(apex.y1 - chordMidY) > 6, "3D arch apex must separate visibly from straight chord");

      // Clicking the visible arch apex hits the duplicate edge and fires onEdgeClick
      canvas3d.dispatch("pointerdown", { button: 0, pointerId: 9, clientX: apex.x1, clientY: apex.y1 });
      view._handlePointerUp({ button: 0, pointerId: 9, clientX: apex.x1, clientY: apex.y1 });
      assert.equal(clickedEdge?.id, "e:dup:a:b");

      // Dormant webglcontextlost while deactivated (2D mode) still prevents default & recovers cleanly on reactivate
      view.deactivate();
      assert.equal(view.isActive(), false);
      let dormantPrevented = false;
      gl._lost = true;
      canvas3d.dispatch("webglcontextlost", { preventDefault() { dormantPrevented = true; } });
      assert.equal(dormantPrevented, true, "context lost listener must remain bound while dormant in 2D");
      // Cannot activate while GL context is still lost
      assert.equal(view.activate(), false);
      assert.equal(view.isActive(), false);

      // Once restored while dormant, next activate() lazily recompiles shaders and succeeds
      const linksBeforeRestore = gl._calls.linkProgram;
      gl._lost = false;
      canvas3d.dispatch("webglcontextrestored", {});
      assert.equal(gl._calls.linkProgram, linksBeforeRestore, "dormant restore stays lazy until reactivated");
      assert.equal(view.activate(), true);
      assert.equal(view.isActive(), true);
      assert.equal(gl._calls.linkProgram, linksBeforeRestore + 5);

      // Topics-mode (atlas.enabled) prefers `node.topicHome` over `node.nebulaTopic`
      graph.atlas = {
        enabled: true,
        data: graph.topicMap,
        index: {
          groups: [
            { key: "atlas_g0", name: "Topic Zero", hue: 196, place: { x: 120, y: -40, r: 160 } },
          ],
        },
      };
      for (const n of graph.nodes) {
        if (n.id === "fact:a" || n.id === "fact:fallback") {
          n.nebulaTopic = "galaxy_t0";
          n.topicHome = "atlas_g0";
        }
      }
      view.syncFromGraph({ refit: false, reason: "topics" });
      assert.equal(view._nebulae3D.length, 1);
      assert.equal(view._nebulae3D[0].key, "atlas_g0");
      assert.equal(view._nebulae3D[0].memberCount, 2);

      // Return to Galaxy mode (Binary Core active) to verify edge-on anti-overlap & Light Theme contrast
      graph.atlas = { enabled: false, data: graph.topicMap };
      view.syncFromGraph({ refit: true, reason: "galaxy" });

      // Capture drawn 2D overlay label calls to verify core anti-overlap & Light Theme contrast
      const drawnLabels = [];
      const origFillText = overlay.getContext("2d").fillText;
      overlay.getContext("2d").fillText = function (text, x, y) {
        drawnLabels.push({ text, x, y, fillStyle: this.fillStyle });
        return origFillText.call(this, text, x, y);
      };

      // A name is drawn only for the target, including at a shallow viewing angle.
      view.setTheme("light");
      view.camera.yaw = view.camera._goalYaw = 1.15;
      view.camera.pitch = view.camera._goalPitch = 0.02;
      const { boiserNode, hakimiNode } = graph.galaxyState.core;
      const names = (hover, select) => {
        graph.selectedId = select?.id || null;
        view._setHovered(hover, null, 0, 0, 0, 0);
        view.syncFromGraph({ reason: "select" });
        drawnLabels.length = 0;
        view._renderFrame();
        return drawnLabels.filter(d => /BOISER|哈基米|Hakimi/.test(d.text)).map(d => d.text);
      };
      assert.deepEqual(names(null, null), []);
      assert.deepEqual(names(hakimiNode, null), ["Hakimi"]);
      assert.equal(drawnLabels.find(d => d.text === "Hakimi").fillStyle, "#86198f");
      assert.deepEqual(names(null, hakimiNode), ["Hakimi"]);
      assert.deepEqual(names(boiserNode, null), ["BOISER"]);
      assert.deepEqual(names(boiserNode, boiserNode), ["BOISER"]);
      assert.deepEqual(names(hakimiNode, boiserNode), ["BOISER", "Hakimi"]);
      const a = drawnLabels.find(d => d.text === "BOISER");
      const b = drawnLabels.find(d => d.text === "Hakimi");
      assert.ok(Math.abs(a.x - b.x) > 44 || Math.abs(a.y - b.y) > 15, "active labels must not overlap");
      assert.deepEqual(names(null, null), []);
      graph.searchHits.set(hakimiNode.id, { rank: 1 });
      assert.deepEqual(names(null, null), [], "a search badge should not restore a permanent core name");

      // destroy() unbinds context listeners too
      view.destroy();
      let postDestroyPrevented = false;
      canvas3d.dispatch("webglcontextlost", { preventDefault() { postDestroyPrevented = true; } });
      assert.equal(postDestroyPrevented, false);
    } finally {
      globalThis.requestAnimationFrame = origRaf;
      globalThis.cancelAnimationFrame = origCancelRaf;
    }
  });
});
