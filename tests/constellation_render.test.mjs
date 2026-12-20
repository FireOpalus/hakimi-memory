import assert from "node:assert/strict";
import test from "node:test";
import { ConstellationGraph } from "../src/hakimi_memory/inspector_ui/constellation.js";
import { labelsByPriority, OverlayDamage } from "../src/hakimi_memory/inspector_ui/constellation_render.js";

function graphWithEdges() {
  const nodes = ["a", "b", "c", "d", "e"].map(id => ({ id: "fact:" + id, kind: "fact" }));
  const nodeById = new Map(nodes.map(n => [n.id, n]));
  const edges = [
    ["a", "b", "has_entity"], ["b", "c", "fact_link"], ["d", "c", "knowledge_memory"],
    ["a", "c", "core_affinity"], ["b", "a", "evidence"], ["a", "b", "projection"],
    ["e", "d", "evidence"], ["c", "c", "fact_link"],
  ].map(([from, to, kind], i) => ({
    id: "e" + i, source: "fact:" + from, target: "fact:" + to, kind,
    srcNode: nodeById.get("fact:" + from), dstNode: nodeById.get("fact:" + to),
  }));
  return Object.assign(Object.create(ConstellationGraph.prototype), {
    nodes, edges, nodeById, galaxyState: {}, atlas: { enabled: false }, selectedId: null,
    searchHits: new Map(), searchPathEdges: new Set(), _searchVersion: 0,
    visibleKinds: new Set(["fact"]), _requestRender() {}, wakeAmbient() {},
  });
}

test("pan reuses visible stars but reads live positions and refreshes time, layer and issue changes", () => {
  const g = graphWithEdges();
  g.atlas.reveal = () => {};
  g.asOfTs = null;
  g.reducedMotion = true;
  const [a, b] = g.nodes;
  Object.assign(a, { created_at: 10, valid_until: 30, superseded_by: b.id });
  Object.assign(b, { created_at: 40, labelAlpha: 1 });
  const initial = g._galaxyLayers();
  assert.ok(initial.stars[0].temporal.supersededGhost);
  g.cam = { x: 15, y: -6, scale: 1.5 };
  a.x = 123;
  assert.equal(g._galaxyLayers(), initial);
  assert.equal(initial.stars[0].node.x, 123);
  g.setAsOfTimestamp(20);
  const past = g._galaxyLayers();
  assert.notEqual(initial, past);
  assert.ok(past.stars[0].temporal.historicalActive);
  assert.ok(!past.stars.some(s => s.node === b));
  assert.equal(b.labelAlpha, 0);
  g.setVisibleKinds([]);
  assert.equal(g._galaxyLayers().stars.length, 0);
  g.setVisibleKinds(["fact"]);
  const restored = g._galaxyLayers();
  g.applyCheckupOverlay({checks: []});
  assert.notEqual(g._galaxyLayers(), restored);
  g._bumpDataRev();
  assert.equal(g._visibleLayerCache, null);
});

test("cached label priority matches stable sort as candidates enter, leave and tie", () => {
  const layers = { stars: Array.from({length: 200}, (_, index) => ({
    index, score: -Infinity, candidate: null,
  })) };
  for (const offset of [0, 4, 4, 23, 2, 0]) {
    const candidates = layers.stars.slice(offset, offset + 160).map(star => ({
      star, placeScore: star.index === offset ? 100 : star.index % 7,
    }));
    const expected = candidates.slice().sort((a, b) => b.placeScore - a.placeScore);
    const actual = labelsByPriority(candidates, layers);
    assert.equal(actual.length, expected.length);
    actual.forEach((item, i) => assert.equal(item, expected[i]));
    assert.ok(layers.stars.every(star => !star.candidate));
  }
});

test("world-space subcluster geometry survives camera motion but updates on physics and inflow", () => {
  const g = graphWithEdges();
  const [a, b] = g.nodes;
  g.asOfTs = null;
  g.alpha = 0;
  g._galaxyLayers();
  Object.assign(a, {x: 40, y: 30, nebulaTopic: "p"});
  Object.assign(b, {x: -70, y: 12, nebulaTopic: "p"});
  const nebula = {key: "p", subClusters: [a, b].map(n => ({key: n.id, memberIds: [n.id]}))};
  const headers = [{nebula, wx: 0, wy: 0, effRx: 100, effRy: 100}];
  const previous = g._collectVisibleSubClusters(headers);
  g.cam = { x: -60, y: 20, scale: 2 };
  assert.equal(g._collectVisibleSubClusters(headers), previous);
  g.inflowActive = true;
  a.x = 77;
  assert.equal(g._collectVisibleSubClusters(headers).get(nebula)[0].wx, 77);
  g.inflowActive = false;
  a.x = 85;
  assert.equal(g._collectVisibleSubClusters(headers).get(nebula)[0].wx, 85);
  g.nodes = [a, b];
  g.edges = [];
  g.alpha = 0.08;
  g._stepPhysics();
  assert.equal(g._visibleLayerCache.clusters, null);
  assert.ok(Number.isFinite(a.x) && a.x !== 85);
  assert.equal(g._collectVisibleSubClusters(headers).get(nebula)[0].wx, a.x);
  assert.equal(g._collectVisibleSubClusters([]).size, 0);
});

function pointerGraph() {
  const g = graphWithEdges();
  const clicks = [];
  g.nodes.forEach((n, i) => Object.assign(n, {
    x: 40 + i * 300, y: 30, radius: 5, pinnedPos: false, fx: null, fy: null,
  }));
  Object.assign(g, {
    cam: { x: 20, y: 10, scale: 2 }, autoFit: true, asOfTs: null, alpha: 0,
    canvas: { style: {} }, pointer: {}, selectedId: g.nodes[1].id,
    _getCanvasRect: () => ({ left: 10, top: 15 }),
    atlasLabels: [{ bx: 130, by: 60, bw: 70, bh: 20, node: g.nodes[0] }],
    clickableEdgePills: [], threadLines: [],
    callbacks: {
      onEdgeClick: e => clicks.push(e.id),
      onNodePinToggle: n => clicks.push(n.pinnedPos),
      onCanvasClick: () => clicks.push("canvas"),
    },
    selectNode: id => clicks.push(id),
    clearSelection() { this.selectedId = null; },
    flyToNebula: n => clicks.push(n.key),
    reheat: () => assert.fail("panning must not restart physics"),
  });
  const at = (x, y = 70) => ({ button: 0, pointerId: 1, clientX: x + 10, clientY: y + 15 });
  return { g, clicks, at };
}

test("dragging from a star, pinned star, label or empty space only pans the camera", () => {
  for (const [x, pinned] of [[100, false], [100, true], [150, false], [300, false]]) {
    const { g, clicks, at } = pointerGraph();
    const star = g.nodes[0];
    if (pinned) Object.assign(star, { pinnedPos: true, fx: star.x, fy: star.y });
    const before = { ...star };
    const layers = g._galaxyLayers();
    assert.equal(g._hitTestNode(100, 70), star);
    const cells = g._spatialGrid.cells;
    g._onPointerDown(at(x));
    assert.deepEqual(star, before);
    g._onPointerMove(at(x + 3));
    assert.equal(g.cam.x, 20);
    g._onPointerMove(at(x + 25, 60));
    assert.deepEqual(g.cam, { x: 45, y: 0, scale: 2 });
    g._onPointerUp(at(x + 28, 62));
    assert.deepEqual(g.cam, { x: 48, y: 2, scale: 2 });
    assert.equal(g.autoFit, false);
    assert.equal(g._galaxyLayers(), layers);
    assert.equal(g._positionsDirty, false);
    assert.equal(g._hitTestNode(128, 62), star);
    assert.equal(g._spatialGrid.cells, cells);
    assert.deepEqual(star, before);
    assert.equal(g.selectedId, g.nodes[1].id);
    assert.deepEqual(clicks, []);
  }
});

test("panning dismisses the stationary tooltip once and hover resumes at the new position", () => {
  const { g, at } = pointerGraph();
  const hover = [];
  g.callbacks.onHover = node => hover.push(node?.id ?? null);
  g._processHoverPointerMove({ ...at(100), target: g.canvas });
  g._onPointerDown(at(100));
  g._onPointerMove(at(103));
  assert.equal(g.hoveredId, g.nodes[0].id);
  g._onPointerMove(at(110));
  g._onPointerMove(at(125));
  g._onPointerUp(at(125));
  assert.deepEqual(hover, [g.nodes[0].id, null]);
  g._processHoverPointerMove({ ...at(125), target: g.canvas });
  assert.equal(g.hoveredId, g.nodes[0].id);
});

test("star and label taps tolerate jitter, and only a star double click toggles pinning", () => {
  const { g, clicks, at } = pointerGraph();
  const star = g.nodes[0];
  for (const x of [150, 150, 100, 100]) {
    g._onPointerDown(at(x));
    g._onPointerMove(at(x + 4));
    g._onPointerUp(at(x + 2));
  }
  assert.deepEqual(clicks, [star.id, star.id, star.id, true, star.id]);
  assert.deepEqual([star.fx, star.fy], [star.x, star.y]);
  assert.deepEqual(g.cam, { x: 20, y: 10, scale: 2 });
  assert.equal(g.autoFit, true);
});

test("a cancelled press or a pan returning to its origin cannot click or pin a star", () => {
  const { g, clicks, at } = pointerGraph();
  g._onPointerDown(at(100));
  g._onPointerMove({ ...at(300), pointerId: 2 });
  g._onPointerUp({ ...at(300), pointerId: 2 });
  assert.equal(g.pointer.down, true);
  g._onPointerUp({ ...at(100), type: "pointercancel" });
  assert.equal(g.pointer.down, false);
  g._onPointerDown(at(100));
  g._onPointerMove(at(160));
  g._onPointerUp(at(100));
  assert.deepEqual(clicks, []);
  assert.equal(g.cam.x, 20);
  assert.equal(g.nodes[0].fx, null);
});

test("edge, nebula and background clicks still dispatch to their original targets", () => {
  const { g, clicks, at } = pointerGraph();
  g.clickableEdgePills = [{ x: 90, y: 60, w: 20, h: 20, edge: g.edges[0] }];
  g.nebulaHitTargets = [{ x: 220, y: 60, w: 20, h: 20, nebula: { key: "nebula" } }];
  for (const x of [100, 230, 300]) {
    g._onPointerDown(at(x));
    g._onPointerUp(at(x));
  }
  assert.deepEqual(clicks, [g.edges[0].id, "nebula", "canvas"]);
});

test("ordinary focus uses ordered incident edges, including parallel links, projections and cores", () => {
  const g = graphWithEdges();
  for (const { id } of g.nodes) {
    const actual = g._renderEdges(id, null, null);
    assert.deepEqual(actual, g.edges.filter(e => e.source === id || e.target === id));
    assert.equal(g._renderEdges(id, null, null), actual);
  }
  assert.deepEqual(g._renderEdges("missing", null, null), []);
  assert.equal(g._renderEdges("fact:a", "conversation", null), g.edges);
  g.episodeFocus = { raw: false };
  assert.equal(g._renderEdges("fact:a", null, null), g.edges);
  g.episodeFocus = null;
  g.atlas.enabled = true;
  assert.equal(g._renderEdges("fact:a", null, null), g.edges);
});

test("search paths keep non-hit bridges, selected and hovered links in painter order", () => {
  const g = graphWithEdges();
  const candidates = light => g._renderEdges("fact:a", null, light);
  const ids = light => candidates(light).map(e => e.id);
  const a = ["e0", "e3", "e4", "e5"];
  assert.deepEqual(ids(null), a);
  g.selectedId = "fact:e";
  g.hoveredEdge = g.edges[2];
  assert.deepEqual(ids(null), ["e0", "e2", "e3", "e4", "e5", "e6"]);
  g.hoveredEdge = null;
  g.selectedId = null;
  g.searchPathEdges.add("e1");
  g._searchVersion++;
  assert.deepEqual(ids(null), ["e0", "e1", "e3", "e4", "e5"]);
  g.searchHits.set("fact:e", { rank: 1 });
  g._searchVersion++;
  const light = { links: new Map([["e7", {}]]) };
  assert.deepEqual(ids(light), ["e0", "e1", "e3", "e4", "e5", "e6", "e7"]);
  assert.equal(candidates(light), candidates(light));
  assert.deepEqual(ids(null), ["e0", "e1", "e3", "e4", "e5", "e6"]);
  g.clearSearchOverlay();
  assert.deepEqual(ids(null), a);
});

test("checkup replaces the render index without adding retrieval neighbors", () => {
  const g = graphWithEdges();
  g.xrayMode = true;
  assert.deepEqual(g._renderEdges(null, null, null), []);
  g.applyCheckupOverlay({ checks: [{ id: "duplicate_facts", items: [
    { duplicate_fact_id: "c", canonical_fact_id: "d", similarity: 0.99 },
  ] }] });
  const dup = g.edges.at(-1);
  assert.equal(dup.kind, "duplicate");
  assert.deepEqual(g._renderEdges(null, null, null), [dup]);
  assert.equal(g._renderEdges("fact:a", null, null).at(-1), dup);
  g.xrayMode = false;
  assert.ok(!g._renderEdges("fact:a", null, null).includes(dup));
  g.onlyIssues = true;
  assert.deepEqual(g._renderEdges(null, null, null), [dup]);
  g.applyCheckupOverlay({ checks: [] });
  assert.deepEqual(g._renderEdges(null, null, null), []);
});

test("moving cores are hit at live coordinates, ordinary movement still rebuilds the grid", () => {
  const g = graphWithEdges();
  const [a, b] = g.nodes;
  Object.assign(g, { cam: { x: 0, y: 0, scale: 1 }, asOfTs: null });
  g.nodes.forEach((n, i) => Object.assign(n, { x: i * 300, y: 0, radius: 5 }));
  g.galaxyState.core = { coreIds: new Set([a.id]) };
  assert.equal(g._hitTestNode(0, 0), a);
  const cells = g._spatialGrid.cells;
  a.y = 500;
  assert.equal(g._hitTestNode(0, 0), null);
  assert.equal(g._hitTestNode(0, 500), a);
  assert.equal(g._spatialGrid.cells, cells);
  b.x = 2000;
  g._positionsDirty = true;
  assert.equal(g._hitTestNode(2000, 0), b);
  assert.notEqual(g._spatialGrid.cells, cells);
});

test("overlay erases the prior physical footprint across camera changes and disappearance", () => {
  const d = new OverlayDamage(), calls = [];
  const ctx = { clearRect: (...args) => calls.push(args) };
  const cam = { x: 10, y: 20, scale: 0.5 };
  const next = () => d.begin(ctx, 1000, 800, cam, 1.8);
  next();
  d.circle(10, 10, 3);
  d.circle(11, 10, 3);
  d.circle(-1000, -1000, 1);
  assert.equal(calls.length, 0);
  Object.assign(cam, { x: 0, y: 0, scale: 2 });
  next();
  assert.deepEqual(calls, [[22, 40, 11, 10]]);
  d.circle(0, 0, 5);
  next();
  assert.deepEqual(calls.at(-1), [0, 0, 20, 20]);
  next();
  assert.equal(calls.length, 2);
});

test("wide or densely scattered effects fall back to a bounded full clear", () => {
  const d = new OverlayDamage(), calls = [];
  const next = () => d.begin({clearRect: (...r) => calls.push(r)}, 1024, 512, {x: 0, y: 0, scale: 1}, 1);
  next();
  d.cover(-500, -500, 1000, 500);
  next();
  for (let i = 0; i < 40; i++) d.circle(i * 25, i * 12, 2);
  next();
  assert.deepEqual(calls, [[0, 0, 1024, 512], [0, 0, 1024, 512]]);
  // A dense but compact cluster still needs just one small clear.
  for (let i = 0; i < 40; i++) d.circle(i * 2, 300, 2);
  next();
  assert.deepEqual(calls.slice(2), [[0, 296, 82, 8]]);
});

test("X-Ray clears its last ring once on the overlay and never erases the single-canvas base", () => {
  const calls = [];
  const ctx = {
    save() {}, restore() {}, setTransform() {}, scale() {}, translate() {},
    beginPath() {}, arc() {}, stroke() {}, clearRect(...rect) { calls.push(rect); },
  };
  const g = Object.assign(graphWithEdges(), {
    dpr: 2, cam: { x: 10, y: 12, scale: 1 }, overlayCanvas: { width: 1000, height: 800, style: {} },
    _overlayAccents: {
      reticles: [], searchReticles: [], flowOrbs: [], searchStreaks: [],
      xrayRings: [{ x: 20, y: 25, radius: 7, lineWidth: 2, color: "#fff", alpha: 1, seed: 0 }],
    },
  });
  const draw = clear => g._renderOverlayAccents(ctx, 1000, 1, true, { clear });
  draw(false);
  draw(false);
  assert.equal(g.overlayCanvas.style.clipPath, undefined);
  draw(true);
  assert.match(g.overlayCanvas.style.clipPath, /^inset\(/);
  assert.deepEqual(calls, []);
  g.cam.x = 99;
  g._overlayAccents.xrayRings.length = 0;
  draw(true);
  draw(true);
  assert.deepEqual(calls, [[42, 56, 36, 36]]);
  assert.equal(g.overlayCanvas.style.clipPath, "");
});

test("compositing bounds contain moving effects without restyling every pulse", () => {
  const d = new OverlayDamage(), styles = [];
  const canvas = { style: { set clipPath(value) { styles.push(value); } } };
  const draw = (...xs) => {
    d.begin({ clearRect() {} }, 1600, 800, { x: 0, y: 0, scale: 1 }, 1);
    for (const x of xs) d.circle(x, 400, 18);
    d.present(canvas);
    assert.ok(d.clip.l <= d.left && d.clip.r >= d.right && d.clip.t <= d.top && d.clip.b >= d.bottom);
  };
  draw(800);
  assert.equal(styles[0], "inset(329px 679px 329px 679px)");
  draw(780);
  draw(830);
  assert.equal(styles.length, 1);
  draw(0, 1600);
  assert.equal(styles[1], "inset(329px 0px 329px 0px)");
  draw(1599);
  assert.equal(styles.length, 3);
});
