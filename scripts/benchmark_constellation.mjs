/**
 * Compare the inspector JS at a Git revision with the working tree.
 * Run scripts/preview_galaxy_constellation.py --mode demo --density realistic
 * with a fresh --data-dir, then (Playwright and Chrome required):
 *   node scripts/benchmark_constellation.mjs <revision> [demo port] [frames] [rounds]
 * An optional zero rounds runs just the deterministic frame comparison.
 * The benchmark uses the same loopback demo server and graph responses for
 * both versions. It never switches branches or instruments the production app.
 */
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { createRequire } from "node:module";
import { basename } from "node:path";

const { chromium } = createRequire(import.meta.url)("playwright");
const [, , ref = "HEAD", port = "18152", frames = "120", rounds = "2"] = process.argv;
assert.ok(Number.isInteger(+frames) && +frames > 0 && Number.isInteger(+rounds) && +rounds >= 0);
const revision = execFileSync("git", ["rev-parse", "--verify", "--end-of-options", ref + "^{commit}"], {encoding: "utf8"}).trim();
const base = "http://127.0.0.1:" + Number(port);
const viewport = { width: 1440, height: 900 };
const snapshots = new Map();
const scripts = new Map();

async function openGraph(browser, version) {
  const page = await browser.newPage({ viewport, deviceScaleFactor: 2, colorScheme: "dark", reducedMotion: "no-preference" });
  const errors = [];
  page.on("pageerror", e => errors.push(e.message));
  const auth = await page.request.post(base + "/api/auth/login", {data: {token: "galaxy-preview"}});
  assert.equal(auth.status(), 200, "Use an isolated preview in demo mode");
  await page.route(base + "/api/graph/constellation?*", async route => {
    const url = route.request().url();
    if (!snapshots.has(url)) {
      const response = await route.fetch({timeout: 90000});
      assert.equal(response.status(), 200);
      snapshots.set(url, await response.body());
    }
    await route.fulfill({body: snapshots.get(url), contentType: "application/json"});
  });
  await page.route(base + "/static/**/*.js", async route => {
    const name = basename(new URL(route.request().url()).pathname);
    let body;
    if (version === "before") {
      if (!scripts.has(name)) {
        scripts.set(name, execFileSync("git", ["show", revision + ":src/hakimi_memory/inspector_ui/" + name], {encoding: "utf8"}));
      }
      body = scripts.get(name);
    } else {
      body = await (await route.fetch()).text();
    }
    if (name === "app.js") body += "\nwindow.benchGraph = graph;\n";
    await route.fulfill({body, contentType: "text/javascript"});
  });
  await page.goto(base);
  const settled = tier => window.benchGraph?.dataTier === tier && !benchGraph.inflowActive &&
    !benchGraph._needsHighFps() && benchGraph.rafId === null && benchGraph._ambientTimer === null;
  await page.waitForFunction(settled, "galaxy", {timeout: 90000});
  await page.evaluate(() => benchGraph.zoomBy(1.3));
  await page.waitForFunction(settled, "full", {timeout: 90000});
  assert.deepEqual(errors, []);
  return {page, errors};
}

// Pass the same camera trajectory, pointer events and animation timestamps
// to both engines. Only replace the scheduler; time the real tick / handlers.
async function exercise({ count, check }) {
  const g = window.benchGraph;
  const frame = () => new Promise(requestAnimationFrame);
  const tip = document.getElementById("graph-tooltip");
  g.stop();
  g.running = true;
  g._requestRender = g._scheduleNextFrame = () => {};
  g.clock = 0;
  g._lastFrameTime = 10000;
  g.invalidateScene();
  let tick = 0;
  const advance = () => g._tick(10000 + ++tick * 1000 / 60);
  // Refresh orbit and label hit boxes at a common time before picking points.
  advance();
  const camera = {...g.cam};
  const facts = g.nodes.filter(n => n.kind === "fact" && g.isNodeVisible(n));
  const targets = [];
  for (const n of facts) {
    const {x, y} = g.worldToScreen(n.x, n.y);
    const {top, right, left, bottom} = g.viewportInsets;
    if (x < left + 20 || y < top + 20 || x > g.width - right - 20 || y > g.height - bottom - 20) continue;
    if (g._hitTestNode(x, y) === n && !g._hitTestLabel(x, y)) targets.push({n, x, y});
    if (targets.length === 24) break;
  }
  if (targets.length < 5) throw Error("Need visible fact targets in the demo");
  const point = (i, move = false) => {
    const p = targets[move ? Math.floor(i / 6) % targets.length : 0];
    g._processHoverPointerMove({target: g.canvas, clientX: p.x + (i % 6) * .05, clientY: p.y});
  };
  const clear = () => g._setHovered(null, null, 0, 0);
  const metrics = {}, hashes = {}, hits = [];
  const fp = async canvas => {
    const image = canvas.getContext("2d").getImageData(0, 0, canvas.width, canvas.height);
    const bytes = await crypto.subtle.digest("SHA-256", image.data);
    return Array.from(new Uint8Array(bytes), b => b.toString(16).padStart(2, "0")).join("");
  };
  const capture = async name => {
    const box = tip.hidden ? null : tip.getBoundingClientRect();
    if (box && (box.left < 0 || box.top < 0 || box.right > innerWidth || box.bottom > innerHeight)) {
      throw Error("Tooltip outside viewport at " + name);
    }
    hashes[name] = {
      base: await fp(g.canvas), overlay: await fp(g.overlayCanvas),
      tooltip: box && { text: tip.innerText, x: box.x, y: box.y, width: box.width, height: box.height },
    };
  };
  let pixels = 0, measures = 0, rebuilds = 0, baseDraws = 0;
  const watch = (object, key, countCall) => {
    const fn = object[key];
    object[key] = function(...args) {
      countCall(...args);
      return fn.apply(this, args);
    };
  };
  watch(g.overlayCtx, "clearRect", (x, y, w, h) => { pixels += w * h; });
  watch(tip, "getBoundingClientRect", () => measures++);
  watch(g._getSpatialGrid(), "rebuild", () => rebuilds++);
  watch(g, "_ensureBackdrop", () => baseDraws++);
  const scenario = async (name, input = () => {}, length = count) => {
    const costs = [], gaps = [];
    let stamp = await frame();
    const hoverIds = new Set();
    pixels = measures = rebuilds = baseDraws = 0;
    for (let i = 0; i < length; i++) {
      const t0 = performance.now();
      input(i);
      advance();
      costs.push(performance.now() - t0);
      if (name === "sameTarget" || name === "sweep") hits.push(g.hoveredId ?? g.hoveredEdge?.id ?? null);
      if (g.hoveredId) hoverIds.add(g.hoveredId);
      if (check && [0, 7, length - 1].includes(i)) await capture(name + "-" + i);
      const next = await frame();
      gaps.push(next - stamp);
      stamp = next;
    }
    const pct = (a, p) => +a.slice().sort((x, y) => x - y)[Math.floor((a.length - 1) * p)].toFixed(2);
    metrics[name] = {
      frames: length, ms50: pct(costs, .5), ms95: pct(costs, .95),
      msMean: +(costs.reduce((a, b) => a + b, 0) / length).toFixed(3),
      gap50: pct(gaps, .5), gap95: pct(gaps, .95), over25: gaps.filter(t => t > 25).length,
      clearPercent: +(pixels * 100 / length / g.overlayCanvas.width / g.overlayCanvas.height).toFixed(4),
      measures, rebuilds, baseDraws, hovered: hoverIds.size,
    };
  };

  // Keep warmup, shader/font initialization and readback out of timing.
  for (let i = 0; i < 36; i++) { await frame(); point(i, true); advance(); }
  clear();
  for (let i = 0; i < 36; i++) { await frame(); advance(); }
  // Compare the same animation time, independent of the last cached frame
  // at which the startup label and node transitions stopped repainting.
  g.invalidateScene();
  advance();
  if (check) await capture("overview");
  const n = check ? 24 : count;
  await scenario("sameTarget", i => point(i), n);
  await scenario("sweep", i => point(i, true), n);
  clear();
  await scenario("panZoom", i => {
    const phase = (i + 1) / n * 2 * Math.PI;
    g.cam.x = camera.x + Math.sin(phase) * 92;
    g.cam.scale = camera.scale * (1.15 - .15 * Math.cos(phase));
  }, n);
  Object.assign(g.cam, camera);
  const results = targets.slice(0, 5).map(({n}, i) => ({layer: "facts", id: n.raw_id, rank: i + 1}));
  g.setSearchOverlay({ results }, {fly: false});
  g.searchStart = g._lastFrameTime;
  await scenario("searchReveal", undefined, check ? 30 : Math.min(count, 120));
  while (g._lastFrameTime - g.searchStart < 2300 || g._lerpsActive) {
    if (g._lastFrameTime - g.searchStart > 5000) throw Error("Search never settled");
    await frame();
    advance();
  }
  await scenario("searchSteady", undefined, n);
  if (baseDraws !== 0 || !g._overlayAccents.searchReticles.length) throw Error("Invalid steady-state test");
  g.clearSearchOverlay();
  g.applyCheckupOverlay({ checks: [{ id: "duplicate_facts", items: [
    {duplicate_fact_id: results[0].id, canonical_fact_id: results[1].id, similarity: .95},
  ] }] });
  g.setXrayMode(true);
  await scenario("xray", undefined, n);
  g.setXrayMode(false);
  g.applyCheckupOverlay({checks: []});
  if (check) {
    await scenario("fadeOut", undefined, 36);
    g.selectedId = targets[1].n.id;
    await scenario("selected", i => point(i, true), 24);
    clear();
    g.selectedId = null;
    document.getElementById("theme-toggle-btn").click();
    await scenario("light", i => point(i, true), 24);
    g.reducedMotion = true;
    clear();
    await scenario("reduced", undefined, 10);
  }
  g.stop();
  const targetsUsed = targets.map(({n, x, y}) => [n.id, x, y]);
  return {nodes: g.nodes.length, edges: g.edges.length, dpr: g.dpr, camera, metrics, hashes, targetsUsed, hits};
}

const browser = await chromium.launch({channel: "chrome", headless: true});
const runs = [];
let trajectory;
try {
  const run = async (version, check = false) => {
    console.error(version, check ? "pixels" : "timings");
    const {page, errors} = await openGraph(browser, version);
    const {targetsUsed, hits, ...data} = await page.evaluate(exercise, {count: Number(frames), check});
    assert.deepEqual(errors, []);
    await page.close();
    if (!check) {
      const input = {targetsUsed, hits, camera: data.camera, nodes: data.nodes, edges: data.edges, dpr: data.dpr};
      trajectory ??= input;
      assert.deepEqual(input, trajectory, "Graph, pointer path or hover results changed between runs");
    }
    return data;
  };
  for (let i = 0; i < Number(rounds); i++) {
    for (const version of i % 2 ? ["after", "before"] : ["before", "after"]) {
      const {hashes, ...data} = await run(version);
      runs.push({version, ...data});
    }
  }
  const before = await run("before", true);
  const after = await run("after", true);
  const mismatches = Object.keys(before.hashes).filter(k => {
    const a = before.hashes[k], b = after.hashes[k];
    if (a.base !== b.base || a.overlay !== b.overlay || a.tooltip?.text !== b.tooltip?.text) return true;
    // Composited tooltips snap to a physical pixel instead of a fractional layout offset.
    return a.tooltip && ["x", "y", "width", "height"].some(dim => Math.abs(a.tooltip[dim] - b.tooltip[dim]) > .5);
  });
  console.log(JSON.stringify({revision, browser: browser.version(), viewport, runs, trajectory,
    comparisons: Object.keys(before.hashes).length, mismatches, reference: before.hashes, candidate: after.hashes}, null, 2));
  assert.deepEqual(mismatches, [], "canvas / tooltip mismatch");
} finally {
  await browser.close();
}
