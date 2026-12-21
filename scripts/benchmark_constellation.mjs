/**
 * Compare the inspector JS at a Git revision with the working tree.
 * Run scripts/preview_galaxy_constellation.py --mode demo --density realistic
 * with a fresh --data-dir, then (Playwright and Chrome required):
 *   node scripts/benchmark_constellation.mjs <revision> [demo port] [frames] [rounds] [--large]
 * For the 10k layout + camera benchmark, start the demo with --density 10k
 * and append --large after the positional arguments.
 * An optional zero rounds runs just the deterministic frame comparison.
 * The benchmark uses the same loopback demo server and graph responses for
 * both versions. It never switches branches or instruments the production app.
 */
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { createRequire } from "node:module";
import { basename } from "node:path";

const { chromium } = createRequire(import.meta.url)("playwright");
const large = process.argv.includes("--large");
const [, , ref = "HEAD", port = "18152", frames = "120", rounds = "2"] =
  process.argv.filter(arg => arg !== "--large");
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
  // Intercept the module worker imports as well as the page's ES modules.
  await page.context().route(base + "/static/**/*.js", async route => {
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
    if (name === "galaxy_worker_client.js") body += `\nglobalThis.benchVersion = "${version}";\n`;
    await route.fulfill({body, contentType: "text/javascript"});
  });
  await page.goto(base);
  const settled = tier => window.benchGraph?.dataTier === tier && !benchGraph.inflowActive &&
    !benchGraph._needsHighFps() && benchGraph.rafId === null && benchGraph._ambientTimer === null;
  await page.waitForFunction(settled, "galaxy", {timeout: 90000});
  let transition;
  if (large) {
    const workers = await Promise.all(page.workers().map(w => w.evaluate(() => globalThis.benchVersion)));
    assert.ok(workers.includes(version), "Layout worker revision not verified");
    const galaxyUrl = [...snapshots.keys()].find(url => new URL(url).searchParams.get("tier") === "galaxy");
    const fullUrl = new URL(galaxyUrl);
    fullUrl.searchParams.set("tier", "full");
    if (!snapshots.has(fullUrl.href)) {
      const response = await page.request.get(fullUrl.href, {timeout: 90000});
      assert.equal(response.status(), 200);
      snapshots.set(fullUrl.href, await response.body());
    }
    transition = await page.evaluate(measureUpgrade);
    assert.equal(transition.initialNodes, 3074);
    assert.equal(transition.fullNodes, 10000);
  } else {
    await page.evaluate(() => benchGraph.zoomBy(1.3));
  }
  await page.waitForFunction(settled, "full", {timeout: 90000});
  assert.deepEqual(errors, []);
  return {page, errors, transition};
}

// Native animation scheduling, cached identical API bodies. Time the client
// call separately from the zoom-to-full interval (which includes transport,
// JSON parsing, installation, HUD work and the next animation callback).
async function measureUpgrade() {
  const g = window.benchGraph;
  const initialNodes = g.nodes.length;
  const client = g._getLayoutWorker();
  const compute = client.compute;
  let workerMs, workerOK;
  client._worker.addEventListener("message", e => { workerOK = e.data.ok; }, {once: true});
  client.compute = async function (params) {
    const start = performance.now();
    const result = await compute.call(this, params);
    workerMs = performance.now() - start;
    return result;
  };
  const raf = () => new Promise(requestAnimationFrame);
  let stamp = await raf();
  const start = performance.now();
  g.zoomBy(1.3);
  let maxGap = 0;
  while (g.dataTier !== "full") {
    const next = await raf();
    maxGap = Math.max(maxGap, next - stamp);
    stamp = next;
    if (performance.now() - start > 60000) throw Error("Full graph timeout");
  }
  delete client.compute;
  if (!workerOK || !workerMs) throw Error("Unexpected synchronous layout fallback");
  return {initialNodes, fullNodes: g.nodes.length, workerMs, fullMs: performance.now() - start, maxGap};
}

// Pass the same camera trajectory, pointer events and animation timestamps
// to both engines. Only replace the scheduler; time the real tick / handlers.
async function exercise({ count, check, large }) {
  const g = window.benchGraph;
  const frame = () => new Promise(requestAnimationFrame);
  const tip = document.getElementById("graph-tooltip");
  g.stop();
  g.running = true;
  g._requestRender = g._scheduleNextFrame = () => {};
  g.clock = 0;
  g._coreClock = 0;
  g._lastFrameTime = 10000;
  g.invalidateScene();
  let tick = 0;
  const advance = () => g._tick(10000 + ++tick * 1000 / 60);
  // Refresh orbit and label hit boxes at a common time before picking points.
  advance();
  const camera = {...g.cam};
  // Compare all final positions at the same orbit time, not just hit targets.
  const coordinates = large ? Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256",
    new TextEncoder().encode(JSON.stringify(g.nodes.map(n => [
      n.id, n.x, n.y, n.homeX, n.homeY, n.galaxyRole, n.nebulaTopic, n.nebulaSubTopic,
    ])))
  ))).map(b => b.toString(16).padStart(2, "0")).join("") : undefined;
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
      core: g._coreLayer?.visible ? {
        hash: await fp(g._coreLayer.canvas),
        left: g._coreLayer.left,
        top: g._coreLayer.top,
        width: g._coreLayer.width,
        height: g._coreLayer.height,
      } : null,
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
  if (large) {
    // Cover plain panning, the star-dust crossfade, dense labels and deep
    // zoom. Keep the same painter, camera paths and frame counts in both.
    for (const [name, factor, span] of [
      ["pan", 1, 0], ["blend", 1.38, .16], ["detail", 1.84, .20], ["deep", 3.4, .30],
    ]) {
      await scenario(name, i => {
        const phase = (i + 1) / n * 2 * Math.PI;
        g.cam.x = camera.x + Math.sin(phase) * 92;
        g.cam.scale = camera.scale * factor * (1 + span * .5 * (1 - Math.cos(phase)));
      }, n);
    }
  }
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
  return {nodes: g.nodes.length, edges: g.edges.length, dpr: g.dpr, camera, coordinates, metrics, hashes, targetsUsed, hits};
}

let browser = await chromium.launch({channel: "chrome", headless: true});
const runs = [];
let trajectory;
try {
  const run = async (version, check = false) => {
    console.error(version, check ? "pixels" : "timings");
    const {page, errors, transition} = await openGraph(browser, version);
    const {targetsUsed, hits, ...data} = await page.evaluate(exercise, {count: Number(frames), check, large});
    assert.deepEqual(errors, []);
    await page.close();
    if (!check) {
      const input = {targetsUsed, hits, camera: data.camera, coordinates: data.coordinates,
        nodes: data.nodes, edges: data.edges, dpr: data.dpr};
      trajectory ??= input;
      assert.deepEqual(input, trajectory, "Graph, pointer path or hover results changed between runs");
    }
    return {...data, transition, ...(check ? {targetsUsed, hits} : {})};
  };
  for (let i = 0; i < Number(rounds); i++) {
    for (const version of i % 2 ? ["after", "before"] : ["before", "after"]) {
      const {hashes, ...data} = await run(version);
      runs.push({version, ...data});
    }
  }
  if (large) {
    // GPU readback can vary by a single color level on identical runs.
    // Only the exact RGBA comparisons use software Canvas. Never time it.
    await browser.close();
    browser = await chromium.launch({channel: "chrome", headless: true, args: ["--disable-accelerated-2d-canvas"]});
  }
  const before = await run("before", true);
  const after = await run("after", true);
  assert.equal(after.coordinates, before.coordinates, "Layout coordinates or roles changed");
  assert.deepEqual(after.targetsUsed, before.targetsUsed, "Pointer targets changed");
  assert.deepEqual(after.hits, before.hits, "Pointer hit results changed");
  const mismatches = Object.keys(before.hashes).filter(k => {
    const a = before.hashes[k], b = after.hashes[k];
    const coreMismatch = Boolean(a.core) !== Boolean(b.core) ||
      Boolean(a.core && ["hash", "left", "top", "width", "height"].some(key => a.core[key] !== b.core[key]));
    if (a.base !== b.base || a.overlay !== b.overlay || coreMismatch || a.tooltip?.text !== b.tooltip?.text) return true;
    // Composited tooltips snap to a physical pixel instead of a fractional layout offset.
    return a.tooltip && ["x", "y", "width", "height"].some(dim => Math.abs(a.tooltip[dim] - b.tooltip[dim]) > .5);
  });
  console.log(JSON.stringify({revision, browser: browser.version(), viewport, runs, trajectory,
    layout: before.coordinates, pixelCanvas: large ? "software" : "default",
    comparisons: Object.keys(before.hashes).length, mismatches, reference: before.hashes, candidate: after.hashes}, null, 2));
  assert.deepEqual(mismatches, [], "canvas / tooltip mismatch");
} finally {
  await browser.close();
}
