import assert from "node:assert/strict";
import test from "node:test";
import { ConstellationGraph } from "../src/hakimi_memory/inspector_ui/constellation.js";
import {
  mountNebulaLabels,
  placeLabels,
  summarizeNebulae,
} from "../src/hakimi_memory/inspector_ui/nebula_labels.js";

function makeGraph(nodes, asOfTs = null, extra = {}) {
  return Object.assign(Object.create(ConstellationGraph.prototype), {
    asOfTs,
    nodes,
    edges: [],
    visibleKinds: new Set(["event", "fact", "entity", "session"]),
    timeRange: { now_ts: 200 },
    callbacks: {},
    cam: { x: 600, y: 350, scale: 1 },
    fitScale: 1,
    width: 1200,
    height: 700,
    viewportInsets: { top: 0, right: 0, bottom: 0, left: 0 },
    externalLabels: true,
    hoveredNebula: null,
    nebulaHitTargets: [],
    _requestRender() {},
    _measureTextWidth(_ctx, _font, text) {
      return [...String(text || "")].reduce((w, c) => w + (c.charCodeAt(0) < 128 ? 8 : 14), 0);
    },
    ...extra,
  });
}

function star(id, created_at, extras = {}) {
  return { id, kind: id.split(":")[0], created_at, zone: 2, ...extras };
}

function makeFixture() {
  const n1 = star("fact:1", 10, {
    nebulaTopic: "hakimi-memory",
    nebulaSubTopic: "hakimi-memory::inspector",
    galaxyRole: "sun",
    entities: ["Inspector", "Canvas"],
    x: -140,
    y: -90,
  });
  const n2 = star("event:1", 12, {
    nebulaTopic: "hakimi-memory",
    nebulaSubTopic: "hakimi-memory::inspector",
    x: -120,
    y: -70,
  });
  const n3 = star("fact:2", 20, {
    nebulaTopic: "hakimi-memory",
    nebulaSubTopic: "hakimi-memory::sync",
    galaxyRole: "sun",
    entities: ["Sync", "Drive"],
    x: -20,
    y: -110,
  });
  const n4 = star("fact:3", 25, {
    nebulaTopic: "hakimi-memory",
    nebulaSubTopic: "hakimi-memory::sync",
    entities: ["Sync"],
    x: 0,
    y: -95,
  });
  const n5 = star("fact:4", 120, {
    nebulaTopic: "hakimi-memory",
    nebulaSubTopic: "hakimi-memory::future-sub",
    galaxyRole: "sun",
    entities: ["FutureSecret"],
    x: 40,
    y: -150,
  });
  const n6 = star("fact:5", 15, {
    nebulaTopic: "stronghold-solver",
    galaxyRole: "sun",
    entities: ["stronghold-solver"],
    x: 240,
    y: 120,
  });
  const n7 = star("event:2", 18, {
    nebulaTopic: "stronghold-solver",
    x: 260,
    y: 135,
  });

  const composite = {
    key: "hakimi-memory",
    name: "hakimi-memory",
    terms: ["hakimi-memory", "Inspector", "Sync"],
    hue: 215,
    x: -60,
    y: -100,
    rx: 190,
    ry: 130,
    subClusters: [
      {
        key: "hakimi-memory::inspector",
        parentKey: "hakimi-memory",
        parentName: "hakimi-memory",
        slot: 0,
        name: "Inspector",
        terms: ["Inspector", "Canvas"],
        hue: 205,
        x: -135,
        y: -85,
        rx: 72,
        ry: 58,
        count: 2,
        memberIds: new Set([n1.id, n2.id]),
        members: [n1, n2],
      },
      {
        key: "hakimi-memory::sync",
        parentKey: "hakimi-memory",
        parentName: "hakimi-memory",
        slot: 1,
        name: "Sync",
        terms: ["Sync", "Drive"],
        hue: 230,
        x: -10,
        y: -102,
        rx: 68,
        ry: 54,
        count: 2,
        memberIds: new Set([n3.id, n4.id]),
        members: [n3, n4],
      },
      {
        key: "hakimi-memory::future-sub",
        parentKey: "hakimi-memory",
        parentName: "hakimi-memory",
        slot: 2,
        name: "FutureSecret",
        terms: ["FutureSecret"],
        hue: 248,
        x: 40,
        y: -150,
        rx: 55,
        ry: 48,
        count: 1,
        memberIds: new Set([n5.id]),
        members: [n5],
      },
    ],
  };

  const standalone = {
    key: "stronghold-solver",
    name: "stronghold-solver",
    terms: ["stronghold-solver"],
    hue: 33,
    x: 250,
    y: 128,
    rx: 120,
    ry: 95,
  };

  return {
    nodes: [n1, n2, n3, n4, n5, n6, n7],
    nebulae: [composite, standalone],
    composite,
    standalone,
  };
}

test("summarizeNebulae(graph, nebulae, 0.9) shows only top-level nebulae", () => {
  const { nodes, nebulae, composite, standalone } = makeFixture();
  const graph = makeGraph(nodes, null);
  const items = summarizeNebulae(graph, nebulae, 0.9);
  assert.deepEqual(
    items.map((g) => [g.name, g.count, Boolean(g.isSubCluster)]),
    [
      ["hakimi-memory", 5, false],
      ["stronghold-solver", 2, false],
    ]
  );
  assert.equal(composite.shownCount, 5);
  assert.equal(standalone.shownCount, 2);
});

test("summarizeNebulae(graph, nebulae) 2-arg call stays backward compatible", () => {
  const { nodes, nebulae } = makeFixture();
  const graph = makeGraph(nodes, null);
  const twoArg = summarizeNebulae(graph, nebulae);
  const zoomOne = summarizeNebulae(graph, nebulae, 1);
  assert.deepEqual(
    twoArg.map((g) => [g.slot, g.name, g.count, g.wx, g.wy, g.neb.key]),
    zoomOne.map((g) => [g.slot, g.name, g.count, g.wx, g.wy, g.neb.key])
  );
  assert.equal(twoArg.length, 2);
});

test("summarizeNebulae(graph, nebulae, 1.5) expands composite nebulae and keeps standalone intact", () => {
  const { nodes, nebulae, composite, standalone } = makeFixture();
  const graph = makeGraph(nodes, null);
  const items = summarizeNebulae(graph, nebulae, 1.5);

  assert.deepEqual(
    items.map((g) => [g.name, g.parentName || null, g.count, Boolean(g.isSubCluster)]),
    [
      ["Inspector", "hakimi-memory", 2, true],
      ["Sync", "hakimi-memory", 2, true],
      ["FutureSecret", "hakimi-memory", 1, true],
      ["stronghold-solver", null, 2, false],
    ]
  );
  // Unique sequential numeric slots prevent dropdown collisions
  assert.deepEqual(
    items.map((g) => g.slot),
    [0, 1, 2, 3]
  );
  assert.equal(composite.shownCount, 5);
  assert.equal(standalone.shownCount, 2);

  // Verify subTarget proxy contract & live coordinates
  const inspector = items[0];
  assert.equal(inspector.wx, -140);
  assert.equal(inspector.wy, -90);
  assert.equal(inspector.neb.key, "hakimi-memory::inspector");
  assert.equal(inspector.neb.parentKey, "hakimi-memory");
  assert.equal(inspector.neb.hue, 205);
  assert.equal(inspector.neb.x, -135);
  assert.equal(inspector.neb.y, -85);
  assert.equal(inspector.neb.rx, 72);
  assert.equal(inspector.neb.ry, 58);

  // Standalone keeps exact nebula object reference
  assert.equal(items[3].neb, standalone);
});

test("summarizeNebulae(graph, nebulae, 1.5) respects asOfTs filtering without leaking future sub-clusters or terms", () => {
  const { nodes, nebulae } = makeFixture();
  // At ts=50: Inspector (2) and Sync (2) exist, FutureSecret (ts=120) does NOT exist
  const graph = makeGraph(nodes, 50);
  const atMid = summarizeNebulae(graph, nebulae, 1.5);
  assert.equal(atMid.length, 3);
  assert.equal(
    atMid.some((g) => g.name.includes("FutureSecret") || (g.parentName || "").includes("FutureSecret")),
    false
  );
  assert.deepEqual(
    atMid.map((g) => [g.neb.key, g.count, Boolean(g.isSubCluster)]),
    [
      ["hakimi-memory::inspector", 2, true],
      ["hakimi-memory::sync", 2, true],
      ["stronghold-solver", 2, false],
    ]
  );
  assert.ok(atMid[0].parentName && !atMid[0].parentName.includes("FutureSecret"));

  // At ts=15: only 1 sub-cluster of composite nebula exists -> stays collapsed as top-level
  graph.asOfTs = 15;
  const atEarly = summarizeNebulae(graph, nebulae, 1.5);
  assert.equal(atEarly.length, 2);
  assert.equal(atEarly.some((g) => g.isSubCluster), false);
  assert.deepEqual(
    atEarly.map((g) => [g.neb.key, g.count]),
    [
      ["hakimi-memory", 2],
      ["stronghold-solver", 1],
    ]
  );
});

test("placeLabels formats parentName subtitle cleanly inside bounds", () => {
  const measure = (text, font = 15) =>
    [...text].reduce((w, c) => w + (c.charCodeAt(0) < 128 ? 0.6 : 1) * font, 0);
  const box = { left: 60, top: 80, right: 1220, bottom: 720 };
  const center = { x: 640, y: 400 };
  const items = [
    {
      slot: 0,
      name: "WDC",
      parentName: "InSituAVE",
      count: 14,
      x: 420,
      y: 340,
      neb: { hue: 215, key: "sub:wdc", parentKey: "insituave" },
    },
    {
      slot: 1,
      name: "stronghold-solver",
      count: 19,
      x: 860,
      y: 420,
      neb: { hue: 33, key: "stronghold-solver" },
    },
  ];
  const placed = placeLabels(items, box, center, 280, measure);
  assert.equal(placed.length, 2);
  const wdc = placed.find((p) => p.name === "WDC");
  assert.equal(wdc.subLabel, "InSituAVE · 14 个节点");
  assert.ok(wdc.left >= box.left && wdc.left + wdc.w <= box.right);
  assert.ok(wdc.w >= measure(wdc.subLabel, 13));
});

test("flyToNebula gracefully frames both parent nebulae and subCluster proxies", () => {
  const { nodes, nebulae, composite } = makeFixture();
  const calls = [];
  const graph = makeGraph(nodes, null, {
    galaxyState: { nebulae },
    _animateCamera(x, y, scale, duration) {
      calls.push({ x, y, scale, duration });
    },
  });

  // 1. Parent nebula
  graph.flyToNebula(composite);
  assert.equal(calls.length, 1);
  assert.ok(Number.isFinite(calls[0].x) && Number.isFinite(calls[0].y));
  assert.ok(calls[0].scale >= 1.35 && calls[0].scale <= 2.2);

  // 2. Sub-cluster proxy with explicit coordinates
  const subProxy = {
    key: "hakimi-memory::inspector",
    parentKey: "hakimi-memory",
    x: -135,
    y: -85,
    rx: 72,
    ry: 58,
    isSubCluster: true,
  };
  graph.flyToNebula(subProxy);
  assert.equal(calls.length, 2);
  assert.ok(Number.isFinite(calls[1].x) && Number.isFinite(calls[1].y));
  assert.ok(calls[1].scale >= calls[0].scale, "sub-cluster flyTo should zoom closer than parent");

  // 3. Minimal sub-cluster proxy without x/y resolves from visible member nodes
  graph.flyToNebula({ key: "hakimi-memory::sync", parentKey: "hakimi-memory" });
  assert.equal(calls.length, 3);
  assert.ok(Number.isFinite(calls[2].x) && Number.isFinite(calls[2].y));
});

test("inline _drawNebulaHeaders cross-fades composite nebulae into sub-clusters and keeps standalone headers", () => {
  const { nodes, nebulae, composite, standalone } = makeFixture();
  const graph = makeGraph(nodes, null, {
    externalLabels: false,
    galaxyState: { nebulae },
  });
  const headers = [
    {
      nebula: composite,
      wx: composite.x,
      wy: composite.y,
      effRx: composite.rx,
      effRy: composite.ry,
      topWy: composite.y - composite.ry,
      bottomWy: composite.y + composite.ry,
      hue: composite.hue,
      isHov: false,
    },
    {
      nebula: standalone,
      wx: standalone.x,
      wy: standalone.y,
      effRx: standalone.rx,
      effRy: standalone.ry,
      topWy: standalone.y - standalone.ry,
      bottomWy: standalone.y + standalone.ry,
      hue: standalone.hue,
      isHov: false,
    },
  ];
  const bounds = { left: 20, top: 20, right: 1180, bottom: 680 };
  const pal = { labelHalo: "rgba(4,8,18,0.56)" };

  function renderAt(zoom) {
    const drawn = [];
    const ctx = {
      globalAlpha: 1,
      font: "",
      textAlign: "",
      textBaseline: "",
      lineJoin: "",
      miterLimit: 2,
      lineWidth: 1,
      strokeStyle: "",
      fillStyle: "",
      save() {},
      restore() {},
      beginPath() {},
      arc() {},
      moveTo() {},
      lineTo() {},
      closePath() {},
      fill() {},
      stroke() {},
      strokeText() {},
      fillText(text) {
        drawn.push({ text, alpha: this.globalAlpha, font: this.font });
      },
    };
    graph._drawNebulaHeaders(ctx, pal, true, headers, null, zoom, null, false, bounds, []);
    return drawn;
  }

  // Far panorama (zoom = 0.9): top-level only
  const farDrawn = renderAt(0.9);
  assert.ok(farDrawn.some((d) => d.text === "hakimi-memory" && d.font.includes("12.5px")));
  assert.ok(farDrawn.some((d) => d.text === "stronghold-solver" && d.font.includes("12.5px")));
  assert.ok(!farDrawn.some((d) => d.text === "Inspector"));

  // Cross-fade mid-point (zoom = 1.29): parent fades down while sub-clusters fade in
  const crossDrawn = renderAt(1.29);
  const crossParent = crossDrawn.find((d) => d.text === "hakimi-memory" && d.font.includes("12.5px"));
  const crossSub = crossDrawn.find((d) => d.text === "Inspector" && d.font.includes("11.5px"));
  assert.ok(crossParent && crossParent.alpha < 0.6 && crossParent.alpha > 0.2);
  assert.ok(crossSub && crossSub.alpha < 0.6 && crossSub.alpha > 0.2);

  // Mid-zoom (zoom = 1.6): composite parent hidden, sub-clusters shown with breadcrumb, standalone intact
  const midDrawn = renderAt(1.6);
  assert.ok(!midDrawn.some((d) => d.text === "hakimi-memory" && d.font.includes("12.5px")));
  assert.ok(midDrawn.some((d) => d.text === "Inspector" && d.font.includes("11.5px")));
  assert.ok(midDrawn.some((d) => d.text === "Sync" && d.font.includes("11.5px")));
  assert.ok(midDrawn.some((d) => d.text === "stronghold-solver" && d.font.includes("12.5px")));
  assert.ok(midDrawn.some((d) => d.text.startsWith("hakimi-memory ·") && d.font.includes("10px")));

  // Time replay at mid-zoom (asOfTs = 50): FutureSecret is hidden
  graph.asOfTs = 50;
  composite.historicalTitle = "Canvas";
  standalone.historicalTitle = "stronghold-solver";
  const replayTexts = renderAt(1.6).map((d) => d.text);
  assert.ok(!replayTexts.some((t) => t.includes("FutureSecret")));
  assert.ok(replayTexts.includes("stronghold-solver"));

  // Inline hit targets are populated for both parent (zoom=0.9) and sub-cluster (zoom=1.6) headers
  graph.asOfTs = null;
  renderAt(0.9);
  assert.ok(graph.nebulaHitTargets.some((t) => t.nebula === composite));
  assert.ok(graph.nebulaHitTargets.some((t) => t.nebula === standalone));
  const compTarget = graph.nebulaHitTargets.find((t) => t.nebula === composite);
  assert.equal(graph._hitTestNebula(compTarget.x + compTarget.w / 2, compTarget.y + compTarget.h / 2), composite);

  renderAt(1.6);
  const subTarget = graph.nebulaHitTargets.find(
    (t) => t.nebula?.isSubCluster === true && t.nebula?.key === "hakimi-memory::inspector"
  );
  assert.ok(subTarget, "expected inline hit target for expanded sub-cluster");
  assert.equal(subTarget.nebula.parentKey, "hakimi-memory");
});

test("_drawSemanticNebulae hands off inline nebulaHeaders past externalHandoffZoom and keeps sessionCaption visible", () => {
  const { nodes, nebulae } = makeFixture();
  const sess = star("session:qq1", 5, {
    galaxyRole: "satellite_session",
    zone: 1,
    x: 320,
    y: -180,
  });
  const allNodes = [...nodes, sess];
  const fakeSprite = { canvas: {}, offsetX: -100, offsetY: -80, worldW: 200, worldH: 160, effRx: 100, effRy: 80, envMinY: -80, envMaxY: 80 };
  const graph = makeGraph(allNodes, null, {
    externalLabels: true,
    galaxyState: { nebulae },
    _getNebulaSprite: () => fakeSprite,
  });
  const noopCtx = {
    globalAlpha: 1,
    strokeStyle: "",
    lineWidth: 1,
    save() {},
    restore() {},
    drawImage() {},
    setLineDash() {},
    beginPath() {},
    arc() {},
    stroke() {},
  };

  // Below composite externalHandoffZoom (2.05): nebulaHeaders stays empty, sessionCaption still renders!
  const below = graph._drawSemanticNebulae(noopCtx, {}, true, 1.5, null, false, 1);
  assert.equal(below.nebulaHeaders.length, 0);
  assert.ok(below.sessionCaption, "expected sessionCaption visible even when externalLabels is enabled");

  // Above composite externalHandoffZoom (2.05): nebulaHeaders populates for smooth inline handoff!
  const above = graph._drawSemanticNebulae(noopCtx, {}, true, 2.15, null, false, 1);
  assert.equal(above.nebulaHeaders.length, 2);
  assert.ok(above.sessionCaption);
});

test("mountNebulaLabels refreshes across zoom=1.28 tier and extends fade ceiling to 2.15 only when expanded", () => {
  // Minimal CSP-safe fake DOM to test mountNebulaLabels without a browser
  class FakeEl {
    constructor(tag) {
      this.tagName = tag.toUpperCase();
      this.children = [];
      this.dataset = {};
      this.hidden = false;
      this.title = "";
      this.value = "";
      this.selectedIndex = 0;
      this.textContent = "";
      this.className = "";
      this._attrs = new Map();
      this._classes = new Set();
      this.parent = null;
      this.style = {
        opacity: "",
        fontSize: "",
        width: "",
        transform: "",
        props: new Map(),
        setProperty(k, v) {
          this.props.set(k, String(v));
        },
      };
      this.classList = {
        toggle: (name, force) => {
          if (force) this._classes.add(name);
          else this._classes.delete(name);
        },
      };
    }
    addEventListener() {}
    setAttribute(k, v) {
      this._attrs.set(k, String(v));
    }
    append(...kids) {
      for (const kid of kids) {
        kid.parent = this;
        this.children.push(kid);
      }
    }
    appendChild(kid) {
      kid.parent = this;
      this.children.push(kid);
      return kid;
    }
    replaceChildren(...kids) {
      this.children = [];
      this.append(...kids);
    }
    remove() {
      if (!this.parent) return;
      this.parent.children = this.parent.children.filter((c) => c !== this);
      this.parent = null;
    }
  }

  const prevDoc = globalThis.document;
  const prevNode = globalThis.Node;
  globalThis.Node = FakeEl;
  globalThis.document = {
    createElement: (tag) => new FakeEl(tag),
    createTextNode: (text) => {
      const n = new FakeEl("#text");
      n.textContent = text;
      return n;
    },
  };

  try {
    const { nodes, nebulae } = makeFixture();
    const graph = makeGraph(nodes, null, { galaxyState: { nebulae }, chartRadius: 260 });
    const root = new FakeEl("div");
    const more = new FakeEl("select");
    mountNebulaLabels(graph, root, more);

    const ctx = {
      save() {},
      restore() {},
      beginPath() {},
      moveTo() {},
      lineTo() {},
      arc() {},
      fill() {},
      stroke() {},
      createLinearGradient() {
        return { addColorStop() {} };
      },
    };
    const bounds = { left: 40, top: 60, right: 1160, bottom: 660 };

    // Panorama zoom=1.0: 2 top-level buttons
    graph.cam.scale = 1.0;
    graph.callbacks.onNebulaFrame(ctx, bounds, 1.0, true, false, []);
    assert.equal(root.hidden, false);
    assert.equal(root.children.length, 2);
    assert.deepEqual(
      root.children.map((b) => b.children[0].textContent).sort(),
      ["hakimi-memory", "stronghold-solver"]
    );

    // Cross zoom=1.28 -> zoom=1.5: refreshes into 3 sub-clusters + 1 standalone = 4 buttons
    graph.cam.scale = 1.5;
    graph.callbacks.onNebulaFrame(ctx, bounds, 1.5, true, false, []);
    assert.equal(root.hidden, false);
    assert.equal(root.children.length, 4);
    const inspBtn = root.children.find((b) => b.children[0].textContent === "Inspector");
    assert.ok(inspBtn, "expected expanded Inspector sub-cluster button");
    assert.equal(inspBtn.children[1].textContent, "hakimi-memory · 2 个节点");

    // Fade ceiling extends to 2.15 when sub-clusters are active (still visible at 1.95!)
    graph.cam.scale = 1.95;
    graph.callbacks.onNebulaFrame(ctx, bounds, 1.95, true, false, []);
    assert.equal(root.hidden, false);
    assert.ok(Number(root.style.opacity) > 0.3);

    // Hidden at 2.15
    graph.cam.scale = 2.15;
    graph.callbacks.onNebulaFrame(ctx, bounds, 2.15, true, false, []);
    assert.equal(root.hidden, true);

    // Standalone-only graph keeps 1.85 ceiling
    const standaloneOnly = makeGraph(
      nodes.filter((n) => n.nebulaTopic === "stronghold-solver"),
      null,
      { galaxyState: { nebulae: [nebulae[1]] }, chartRadius: 220 }
    );
    const root2 = new FakeEl("div");
    const more2 = new FakeEl("select");
    mountNebulaLabels(standaloneOnly, root2, more2);
    standaloneOnly.callbacks.onNebulaFrame(ctx, bounds, 1.9, true, false, []);
    assert.equal(root2.hidden, true);
  } finally {
    if (prevDoc === undefined) delete globalThis.document;
    else globalThis.document = prevDoc;
    if (prevNode === undefined) delete globalThis.Node;
    else globalThis.Node = prevNode;
  }
});
