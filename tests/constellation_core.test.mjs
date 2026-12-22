import test from "node:test";
import assert from "node:assert/strict";
import { ConstellationGraph } from "../src/hakimi_memory/inspector_ui/constellation.js";
import { BinaryCoreLayer, drawDiskFlow, paintDiskTexture } from "../src/hakimi_memory/inspector_ui/constellation_core.js";

function surface() {
  const calls = [];
  const gradient = () => ({ addColorStop() {} });
  const ctx = new Proxy({
    createRadialGradient: gradient, createLinearGradient: gradient,
    setTransform(...args) { calls.push(["transform", ...args]); },
    clearRect(...args) { calls.push(["clear", ...args]); },
    moveTo(...args) { calls.push(["move", ...args]); },
  }, { get: (obj, key) => obj[key] ?? (() => {}) });
  return { getContext: () => ctx, width: 0, height: 0, style: {}, hidden: true, calls };
}

function pair() {
  const nodes = ["boiser", "hakimi"].map(id => ({ id, radius: 22 }));
  const core = {
    boiserNode: nodes[0], hakimiNode: nodes[1], binaryRadius: 136, coreScale: 2, exclusionRadius: 440,
    omega: 0.048, baseAngle: -0.42, coreIds: new Set(nodes.map(n => n.id)),
  };
  const g = Object.assign(Object.create(ConstellationGraph.prototype), {
    nodes, galaxyState: { core }, atlas: { enabled: false }, searchHits: new Map(), adjacency: new Map(),
    _coreLayer: new BinaryCoreLayer(surface()), _coreLabels: [], _coreClock: 0, clock: 0,
    _coreView: { pal: { paperKnockout: "#fff" }, isDark: true, scaleSqrt: 1, focusId: null, hasSearch: false },
    width: 1280, height: 720, dpr: 2, cam: { x: 640, y: 360, scale: 0.06 },
    isNodeVisible: n => !n.hidden, _getCoreGlowSprite: () => ({}), _measureTextWidth: () => 44,
    physicsPaused: false, reducedMotion: false, running: true, suspended: false, _docHidden: false,
    rafId: null, _coreRaf: null, _ambientTimer: null, _lastFrameTime: 1000, alpha: 0,
    _overlayAccents: { tidalEdges: [] }, wakeAmbient() {},
  });
  g._boundTick = () => assert.fail("idle animation ran the main graph renderer");
  g._boundCoreFrame = now => g._onCoreFrame(now);
  return g;
}

test("twin canvas uses a bounded, stable backing store with fractional camera coordinates", () => {
  const canvas = surface();
  const layer = new BinaryCoreLayer(canvas);
  const cam = { x: 310.35, y: 200.8 };
  layer.begin(cam, 760, 500, 1.25, 91);
  assert.equal(canvas.hidden, false);
  assert.equal(canvas.width, 240);
  assert.equal(canvas.height, 240);
  assert.equal(canvas.style.transform, "translate(214px, 105px)");
  layer.begin(cam, 760, 500, 1.25, 92);
  assert.deepEqual(canvas.calls.at(-2), ["clear", 0, 0, 240, 240]);
  assert.deepEqual(canvas.calls.at(-1), ["transform", 1.25, 0, 0, 1.25, -267.5, -131.25]);
  layer.begin({ x: -40, y: 10 }, 375, 500, 2, 800);
  assert.equal(canvas.width, 750);
  assert.equal(canvas.height, 1000);
  layer.destroy();
  assert.equal(canvas.hidden, true);
  assert.equal(canvas.width, 0);
  assert.equal(layer.ctx, null);
});

test("quiet cores keep their hit radii but only the active names have text and hit boxes", () => {
  const g = pair();
  const [boiser, hakimi] = g.nodes;
  const text = [];
  g._coreLayer.ctx.fillText = name => text.push(name);
  const draw = (hoveredId, selectedId) => {
    text.length = 0;
    g.hoveredId = hoveredId;
    g.selectedId = selectedId;
    g._paintCoreLayer();
    assert.equal(g._coreLayer.visible, true);
    assert.equal(g._coreLabels.length, text.length);
    assert.equal(g._coreDisks.length, 2);
    return text.slice();
  };
  assert.deepEqual(draw(null, null), []);
  const radii = g._coreDisks.map(d => d.rH);
  for (const n of g.nodes) {
    const p = g.worldToScreen(n.x, n.y);
    assert.equal(g._hitTestNode(p.x, p.y), n);
  }
  assert.deepEqual(draw(hakimi.id, null), ["Hakimi"]);
  assert.deepEqual(g._coreDisks.map(d => d.rH), radii);
  const { bx, by, bw, bh } = g._coreLabels[0];
  assert.equal(g._hitTestLabel(bx + bw / 2, by + bh / 2), hakimi);
  assert.deepEqual(draw(null, hakimi.id), ["Hakimi"]);
  assert.deepEqual(draw(null, null), []);
  assert.equal(g._hitTestLabel(bx + bw / 2, by + bh / 2), undefined);
  assert.deepEqual(draw("fact:a", "fact:b"), []);
  assert.deepEqual(draw(boiser.id, null), ["BOISER"]);
  assert.deepEqual(draw(boiser.id, hakimi.id), ["BOISER", "Hakimi"]);
  g.physicsPaused = true;
  assert.deepEqual(draw(null, boiser.id), ["BOISER"]);
  assert.deepEqual(draw(null, null), []);
});

test("twin names remain clickable, upright and inside the same crop for a complete orbit", () => {
  const g = pair();
  g.selectedId = g.nodes[0].id;
  g.hoveredId = g.nodes[1].id;
  const core = g.galaxyState.core;
  for (const [width, scale, isDark] of [[1280, 0.06, true], [1280, 0.88, true], [410, 0.42, false]]) {
    g.width = width;
    g.cam.x = width / 2;
    g.cam.scale = scale;
    g._coreView.isDark = isDark;
    g._coreView.scaleSqrt = Math.sqrt(scale);
    const reserved = [];
    let backing;
    for (let i = 0; i < 24; i++) {
      g._coreClock = (i * Math.PI / 12 - core.baseAngle) / core.omega;
      g._paintCoreLayer(i === 0 ? reserved : null);
      const layer = g._coreLayer;
      backing ??= layer.canvas.width;
      assert.equal(layer.canvas.width, backing);
      assert.equal(g._coreLabels.length, 2);
      assert.equal(reserved.length, 1);
      for (const { node, bx, by, bw, bh } of g._coreLabels) {
        assert.equal(g._hitTestLabel(bx + bw / 2, by + bh / 2), node);
        for (const rect of [reserved[0], { x: layer.left, y: layer.top, w: layer.width, h: layer.height }]) {
          assert.ok(bx >= rect.x && bx + bw <= rect.x + rect.w);
          assert.ok(by >= rect.y && by + bh <= rect.y + rect.h);
        }
      }
      const [a, b] = g._coreLabels;
      assert.ok(Math.abs(a.bx - b.bx) > a.bw || Math.abs(a.by - b.by) > a.bh);
      const p = g.worldToScreen(a.node.x, a.node.y);
      assert.equal(g._hitTestNode(p.x, p.y), a.node);
    }
    assert.equal(core.binaryRadius, 136);
    if (scale < 0.1) assert.ok(g._coreLayer.width <= 256);
    if (scale > 0.8) assert.ok(g._coreLayer.width <= 608);
  }
});

test("twin idle frames skip the base, grid and overlay and hand control back on input", t => {
  const g = pair();
  const frames = new Map();
  let nextId = 0;
  const previous = globalThis.window;
  globalThis.window = {
    requestAnimationFrame(callback) { frames.set(++nextId, callback); return nextId; },
    cancelAnimationFrame(id) { frames.delete(id); },
  };
  t.after(() => { if (previous === undefined) delete globalThis.window; else globalThis.window = previous; });
  g._renderOverlayAccents = () => assert.fail("empty overlay rendered");
  g._getSpatialGrid = () => assert.fail("grid touched in idle orbit");
  g._render = () => assert.fail("base renderer called");
  g._paintCoreLayer();
  const before = g.nodes[0].x;
  g._scheduleNextFrame();
  g._scheduleNextFrame();
  for (const now of [1016, 1034]) {
    assert.equal(frames.size, 1);
    const cb = frames.get(g._coreRaf);
    assert.equal(cb, g._boundCoreFrame);
    frames.delete(g._coreRaf);
    cb(now);
    assert.equal(g._coreClock, now === 1016 ? 0 : 0.034);
  }
  assert.notEqual(g.nodes[0].x, before);
  g._requestRender();
  assert.equal(g._coreRaf, null);
  assert.equal(frames.size, 1);
  assert.equal(frames.get(g.rafId), g._boundTick);
  g._cancelScheduledFrame();
  g.setPhysicsPaused(true);
  g._cancelScheduledFrame();
  g._scheduleNextFrame();
  assert.equal(frames.size, 0);
  g.setPhysicsPaused(false);
  assert.equal(g.alpha, 0, "resuming must not restart the force simulation");
  g._cancelScheduledFrame();
  for (const flag of ["suspended", "_docHidden", "reducedMotion"]) {
    g[flag] = true;
    g._scheduleNextFrame();
    assert.equal(frames.size, 0);
    g[flag] = false;
  }
  g._scheduleNextFrame();
  g._cancelScheduledFrame();
  assert.equal(frames.size, 0);
});

test("twin layer clears stale hit targets on filtering, leaving the viewport or entering atlas", () => {
  const g = pair();
  g.selectedId = g.nodes[0].id;
  g.hoveredId = g.nodes[1].id;
  g._paintCoreLayer();
  const first = g._coreLabels[0];
  g.nodes[0].hidden = true;
  g._paintCoreLayer();
  assert.equal(g._coreLabels.length, 1);
  assert.equal(g._coreLabels[0].node, g.nodes[1]);
  g.cam.x = -2000;
  g._paintCoreLayer();
  assert.equal(g._coreLayer.visible, false);
  assert.equal(g._hitTestLabel(first.bx, first.by), undefined);
  g.cam.x = 640;
  g._paintCoreLayer();
  assert.equal(g._coreLayer.visible, true);
  g.atlas.enabled = true;
  g._paintCoreLayer();
  assert.equal(g._coreLayer.canvas.hidden, true);
  assert.equal(g._coreLabels.length, 0);
});

test("twin overlays follow active rays and let unrelated ambient accents go to sleep", () => {
  const g = pair();
  g._paintCoreLayer();
  // Simulate an already queued main frame so the callback won't enqueue another.
  g.rafId = 1;
  const angles = [];
  g._renderOverlayAccents = () => angles.push(g.galaxyState.core.currentAngle);
  g._overlayAccents.flowOrbs = [{}];
  g._ambientWakeUntil = 1050;
  g._onCoreFrame(1040);
  g._onCoreFrame(1080);
  assert.equal(angles.length, 1);
  g._overlayAccents.tidalEdges.push({});
  g._onCoreFrame(1120);
  assert.equal(angles.length, 2);
  assert.ok(angles[1] > angles[0]);
  g.physicsPaused = true;
  g._onCoreFrame(1160);
  assert.equal(angles.length, 2);
  assert.equal(g.galaxyState.core.currentAngle, angles[1]);
});

test("twin foreground links use live endpoints and report their changing footprint", () => {
  const g = pair();
  const canvas = surface();
  const regions = [];
  const star = { id: "outside", x: 810, y: 450 };
  for (const time of [1, 12]) {
    g._coreClock = time;
    g._paintCoreLayer();
    assert.equal(g._drawTidalCoreEdge(canvas.getContext(), { idSeed: 0.12 }, g.nodes[0], star,
      true, true, 1, 1, time, false, null, { cover: (...coords) => regions.push(coords) }), true);
  }
  assert.equal(regions.length, 2);
  assert.notDeepEqual(regions[0], regions[1]);
  const segments = canvas.calls.filter(c => c[0] === "move");
  assert.notDeepEqual(segments[0], segments.at(-1));
});

test("drawDiskFlow trails behind +a for BOISER and behind -a for Hakimi", () => {
  const sample = (seconds, gold, light = false) => {
    const ellipses = [];
    const ctx = new Proxy({
      ellipse(_x, _y, _rx, _ry, _rot, start, end) { ellipses.push({ start, end }); },
    }, { get: (obj, key) => (key in obj ? obj[key] : () => {}) });
    drawDiskFlow(ctx, seconds, gold, light, 0.9);
    return ellipses;
  };
  for (const gold of [true, false]) {
    const at1 = sample(1.0, gold);
    const at2 = sample(1.2, gold);
    assert.equal(at1.length, 4);
    const [tail0, head0, tail1, tail2] = at1;
    for (const arc of at1) assert.ok(arc.start < arc.end, "ellipse sweep must be positive");
    const mid = arc => (arc.start + arc.end) / 2;
    const motion = mid(at2[1]) - mid(head0);
    if (gold) {
      assert.ok(motion > 0, "BOISER flow advances in +a");
      assert.ok(mid(tail0) < mid(head0), "BOISER tail must trail behind +a head");
      assert.ok(head0.start - tail0.start > tail0.end - head0.end);
    } else {
      assert.ok(motion < 0, "Hakimi flow advances in -a");
      assert.ok(mid(tail0) > mid(head0), "Hakimi tail must trail behind -a head");
      assert.ok(tail0.end - head0.end > head0.start - tail0.start);
    }
    const anchor0 = mid(head0);
    [tail0, tail1, tail2].forEach((tail, i) => {
      const a = anchor0 + i * Math.PI * 2 / 3;
      if (gold) assert.ok(a - tail.start > tail.end - a);
      else assert.ok(tail.end - a > a - tail.start);
    });
  }
});

test("paintDiskTexture preserves caller globalAlpha < 1 across all fills and strokes", () => {
  for (const gold of [true, false]) {
    const stack = [];
    const ops = [];
    const gradient = () => ({ addColorStop() {} });
    const ctx = new Proxy({
      globalAlpha: 0.36,
      createRadialGradient: gradient,
      createLinearGradient: gradient,
      save() { stack.push(this.globalAlpha); },
      restore() { if (stack.length) this.globalAlpha = stack.pop(); },
      fillRect() { ops.push(["fillRect", this.globalAlpha]); },
      stroke() { ops.push(["stroke", this.globalAlpha]); },
    }, { get: (obj, key) => (key in obj ? obj[key] : () => {}) });
    paintDiskTexture(ctx, 128, gold);
    assert.equal(ctx.globalAlpha, 0.36);
    const fills = ops.filter(([op]) => op === "fillRect");
    const strokes = ops.filter(([op]) => op === "stroke");
    assert.ok(fills.length >= 3 && strokes.length > 10);
    assert.ok(fills.some(([, a]) => a > 0) && strokes.some(([, a]) => a > 0));
    for (const [op, alpha] of ops) {
      assert.ok(alpha >= 0 && alpha <= 0.36 + 1e-6, `${op} exceeded caller globalAlpha: ${alpha}`);
    }
  }
});

test("wide serif nameplates in light mode stay inside the core canvas crop across a full orbit", () => {
  const g = pair();
  g.selectedId = g.nodes[0].id;
  g.hoveredId = g.nodes[1].id;
  const core = g.galaxyState.core;
  g._measureTextWidth = () => 62;
  g._coreView.isDark = false;
  for (const [width, scale] of [[1280, 0.06], [1280, 0.88], [410, 0.42]]) {
    g.width = width;
    g.cam.x = width / 2;
    g.cam.scale = scale;
    g._coreView.scaleSqrt = Math.sqrt(scale);
    for (let i = 0; i < 24; i++) {
      g._coreClock = (i * Math.PI / 12 - core.baseAngle) / core.omega;
      g._paintCoreLayer();
      const layer = g._coreLayer;
      assert.equal(layer.visible, true);
      assert.equal(g._coreLabels.length, 2);
      for (const { bx, by, bw, bh } of g._coreLabels) {
        assert.ok(bx - 1 >= layer.left, `left stroke clipped at angle ${i}, scale ${scale}`);
        assert.ok(bx + bw + 1 <= layer.left + layer.width, `right stroke clipped at angle ${i}, scale ${scale}`);
        assert.ok(by - 1 >= layer.top, `top stroke clipped at angle ${i}, scale ${scale}`);
        assert.ok(by + bh + 1 <= layer.top + layer.height, `bottom stroke clipped at angle ${i}, scale ${scale}`);
      }
    }
  }
});

test("resuming motion from physics pause or reduced motion clears _labelLayoutCache", () => {
  const g = pair();
  g.edges = [];
  g._requestRender = () => {};
  g._cancelScheduledFrame = () => {};
  g.setPhysicsPaused(true);
  g._labelLayoutCache = { sig: "paused", allowedIds: new Set(["n1"]), atlasIds: new Set() };
  g.setPhysicsPaused(false);
  assert.equal(g.physicsPaused, false);
  assert.equal(g._labelLayoutCache, null);

  g._handleReducedMotionChange({ matches: true });
  g._labelLayoutCache = { sig: "reduced", allowedIds: new Set(["n1"]), atlasIds: new Set() };
  g._handleReducedMotionChange({ matches: false });
  assert.equal(g.reducedMotion, false);
  assert.equal(g._labelLayoutCache, null);
});

test("setData clears _coreLabels and hides _coreLayer immediately before the next render", () => {
  const setup = () => {
    const g = pair();
    return Object.assign(g, {
      nodeById: new Map(g.nodes.map(n => [n.id, n])),
      edges: [],
      callbacks: {},
      viewportInsets: { top: 0, right: 0, bottom: 0, left: 0 },
      atlas: { enabled: false, key: "galaxy", saved: new Map(), update() {}, reveal() {}, measure() { return false; } },
      _requestRender() {},
    });
  };

  const g1 = setup();
  g1.selectedId = g1.nodes[0].id;
  g1.hoveredId = g1.nodes[1].id;
  g1._paintCoreLayer();
  assert.equal(g1._coreLabels.length, 2);
  assert.equal(g1._coreLayer.visible, true);
  g1.setData({ nodes: [{ id: "fact:1", kind: "fact", label: "A" }], edges: [] }, { preservePositions: false });
  assert.equal(g1._coreLabels.length, 0);

  const g2 = setup();
  g2.hoveredId = g2.nodes[0].id;
  g2._paintCoreLayer();
  const stale = g2._coreLabels[0];
  assert.equal(g2._coreLayer.visible, true);
  g2.setData({ nodes: [], edges: [] });
  assert.equal(g2._coreLabels.length, 0);
  assert.equal(g2._coreLayer.visible, false);
  assert.equal(g2._coreLayer.canvas.hidden, true);
  assert.equal(g2._hitTestLabel(stale.bx + stale.bw / 2, stale.by + stale.bh / 2), undefined);
});

test("paused or reduced-motion render skips _paintCoreLayer unless a core node has an active reticle driven by this.clock", () => {
  const coreCalls = [];
  const gradient = () => ({ addColorStop() {} });
  const coreCtx = new Proxy({
    createRadialGradient: gradient,
    createLinearGradient: gradient,
    rotate(angle) { coreCalls.push(["rotate", angle]); },
    arc(_x, _y, r, start, end) { coreCalls.push(["arc", r, start, end]); },
  }, { get: (obj, key) => (key in obj ? obj[key] : () => {}) });
  const coreCanvas = { getContext: () => coreCtx, width: 0, height: 0, style: {}, hidden: true };

  const g = pair();
  g._coreLayer = new BinaryCoreLayer(coreCanvas);
  const noopCtx = surface().getContext();
  let baseDraws = 0;
  let corePaints = 0;
  const origPaintCore = g._paintCoreLayer.bind(g);
  Object.assign(g, {
    ctx: noopCtx,
    overlayCtx: noopCtx,
    edges: [],
    callbacks: {},
    nodeById: new Map(g.nodes.map(n => [n.id, n])),
    visibleKinds: new Set(["entity"]),
    searchPathEdges: new Set(),
    duplicateNodes: new Set(),
    viewportInsets: { top: 0, right: 0, bottom: 0, left: 0 },
    _parallaxStars: [],
    _cachedTheme: "dark",
    physicsPaused: true,
    reducedMotion: false,
    _coreClock: 0.5,
    clock: 0,
    _ensureBackdrop() { baseDraws += 1; },
    _renderOverlayAccents() {},
    _paintCoreLayer(...args) { corePaints += 1; return origPaintCore(...args); },
  });

  // Prime _lastBaseSceneSig with no core selected/searched.
  g._render(1000, 0.016);
  assert.equal(baseDraws, 1);
  baseDraws = 0;
  corePaints = 0;
  g.clock = 2.0;
  g._render(1050, 0.016);
  assert.equal(baseDraws, 0, "expected !needsBaseRedraw fast path");
  assert.equal(corePaints, 0, "paused steady render without core reticle must skip _paintCoreLayer");

  // Selected core node: fast path repaints core with reticle advancing on this.clock while orbit stays frozen.
  g.selectedId = g.nodes[0].id;
  g._render(1100, 0.016);
  assert.equal(baseDraws, 1);
  const frozenBoiser = { x: g.nodes[0].x, y: g.nodes[0].y };
  const frozenHakimi = { x: g.nodes[1].x, y: g.nodes[1].y };
  baseDraws = 0;
  corePaints = 0;
  const rotations = [];
  for (const clk of [1.0, 3.0]) {
    coreCalls.length = 0;
    g.clock = clk;
    g._render(1150 + clk * 10, 0.016);
    assert.equal(baseDraws, 0);
    assert.equal(g.nodes[0].x, frozenBoiser.x);
    assert.equal(g.nodes[0].y, frozenBoiser.y);
    assert.equal(g.nodes[1].x, frozenHakimi.x);
    assert.equal(g.nodes[1].y, frozenHakimi.y);
    rotations.push(coreCalls.filter(([op]) => op === "rotate").map(([, a]) => a));
  }
  assert.equal(corePaints, 2);
  assert.ok(rotations[0].some(a => Math.abs(a - 0.38) < 1e-6));
  assert.ok(rotations[1].some(a => Math.abs(a - 1.14) < 1e-6));

  // Core node in searchHits: fast path repaints core and advances search reticle on this.clock.
  g.selectedId = null;
  g.searchHits = new Map([[g.nodes[1].id, { rank: 1 }]]);
  g._searchVersion = 1;
  g._render(1200, 0.016);
  baseDraws = 0;
  corePaints = 0;
  const fullCircles = [];
  for (const clk of [0.25, 0.85]) {
    coreCalls.length = 0;
    g.clock = clk;
    g._render(1250 + clk * 10, 0.016);
    assert.equal(baseDraws, 0);
    assert.equal(g.nodes[0].x, frozenBoiser.x);
    assert.equal(g.nodes[1].y, frozenHakimi.y);
    fullCircles.push(coreCalls.filter(([op, _r, s, e]) => op === "arc" && s === 0 && e > 6).map(([, r]) => r));
  }
  assert.equal(corePaints, 2);
  assert.notDeepEqual(fullCircles[0], fullCircles[1]);

  // Reduced motion with physics unpaused: fast path skips _paintCoreLayer both idle and with a selected core.
  g.reducedMotion = true;
  g.physicsPaused = false;
  g.searchHits = new Map();
  g._searchVersion = 2;
  for (const selectedId of [null, g.nodes[0].id]) {
    g.selectedId = selectedId;
    baseDraws = 0;
    g._render(1300, 0.016);
    assert.equal(baseDraws, 1);
    baseDraws = 0;
    corePaints = 0;
    g.clock += 1.0;
    g._render(1350, 0.016);
    assert.equal(baseDraws, 0, "expected !needsBaseRedraw fast path under reducedMotion");
    assert.equal(corePaints, 0, "reducedMotion steady render must skip _paintCoreLayer");
  }
});

test("double-click pins overview core at canonical binaryRadius and single-pinned pair keeps orbital sweep reservation", () => {
  const g = pair();
  const core = g.galaxyState.core;
  const [boiser, hakimi] = g.nodes;
  g.cam.scale = 0.06;
  g._paintCoreLayer();

  // At overview zoom (scale 0.06), display orbit is 1.4x boosted above canonical binaryRadius.
  const boostedR = Math.hypot(boiser.x, boiser.y);
  assert.ok(boostedR > core.binaryRadius * 1.35);
  const angleBefore = Math.atan2(boiser.y, boiser.x);

  Object.assign(g, {
    canvas: { style: {} },
    callbacks: {},
    pointer: {},
    selectNode() {},
    _panToPointer() {},
    _requestRender() {},
  });
  const clickCore = () => {
    Object.assign(g.pointer, {
      down: true, pointerId: 1, mode: "node", moved: false,
      clickedNode: boiser, clickedEdge: null, clickedNebula: null,
    });
    g._onPointerUp({ pointerId: 1, type: "pointerup" });
  };
  clickCore();
  clickCore();

  assert.equal(boiser.pinnedPos, true);
  assert.ok(Math.abs(Math.hypot(boiser.fx, boiser.fy) - core.binaryRadius) < 1e-6);
  assert.ok(Math.abs(Math.hypot(boiser.x, boiser.y) - core.binaryRadius) < 1e-6);
  assert.ok(Math.abs(Math.atan2(boiser.fy, boiser.fx) - angleBefore) < 1e-6);

  // With 1 of 2 cores pinned, the partner still orbits so _paintCoreLayer reserves the full orbital sweep.
  g.selectedId = boiser.id;
  g.hoveredId = hakimi.id;
  const reserved = [];
  g._paintCoreLayer(reserved);
  assert.equal(reserved.length, 1);
  const sweep = reserved[0];
  const initialHakimiX = hakimi.x;
  let hakimiMoved = false;
  for (let i = 1; i <= 12; i++) {
    g._coreClock = (i * Math.PI / 6 - core.baseAngle) / core.omega;
    g._paintCoreLayer();
    assert.equal(boiser.x, boiser.fx);
    assert.equal(boiser.y, boiser.fy);
    if (Math.abs(hakimi.x - initialHakimiX) > 1) hakimiMoved = true;
    for (const { bx, by, bw, bh } of g._coreLabels) {
      assert.ok(bx >= sweep.x && bx + bw <= sweep.x + sweep.w);
      assert.ok(by >= sweep.y && by + bh <= sweep.y + sweep.h);
    }
  }
  assert.equal(hakimiMoved, true);
});
