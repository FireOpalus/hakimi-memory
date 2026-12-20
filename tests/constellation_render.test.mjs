import assert from "node:assert/strict";
import test from "node:test";
import { ConstellationGraph } from "../src/hakimi_memory/inspector_ui/constellation.js";
import { OverlayDamage } from "../src/hakimi_memory/inspector_ui/constellation_render.js";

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
