import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { activityWindow } from "../src/hakimi_memory/inspector_ui/activity_window.js";
import { fitName, nebulaKeywords, placeInlineLabels, placeLabels, summarizeNebulae } from "../src/hakimi_memory/inspector_ui/nebula_labels.js";
import { activityLift, paintFlight, searchTrace, startFlight } from "../src/hakimi_memory/inspector_ui/sky_motion.js";
import { ConstellationGraph } from "../src/hakimi_memory/inspector_ui/constellation.js";
import { indexTopics } from "../src/hakimi_memory/inspector_ui/topic_map.js";

const measure = (text, font = 15) => [...text].reduce((w, c) => w + (c.charCodeAt(0) < 128 ? .6 : 1) * font, 0);

function projection(nodes, asOfTs = null) {
  return Object.assign(Object.create(ConstellationGraph.prototype), {
    asOfTs, nodes, edges: [], visibleKinds: new Set(["event", "fact", "entity", "session"]),
    timeRange: { now_ts: 100 }, callbacks: {}, _requestRender() {},
  });
}

function star(id, created_at, extras = {}) {
  return { id, kind: id.split(":")[0], created_at, zone: 2, ...extras };
}

function edge(srcNode, dstNode, kind, id) {
  return { id, source: srcNode.id, target: dstNode.id, srcNode, dstNode, kind };
}

test("external captions stay inside asymmetrical HUD insets with nonoverlapping tap targets", () => {
  for (const [w, h] of [[288, 270], [361, 555], [520, 132], [625, 182], [725, 748],
    [950, 400], [1240, 660], [1790, 930]]) {
    const box = { left: 86, top: 102, right: 86 + w, bottom: 102 + h };
    const center = { x: box.left + w / 2, y: box.top + h / 2 };
    const points = Array.from({length: 17}, (_, slot) => {
      const a = slot * 2 * Math.PI / 17;
      return {
        slot, count: 80 - slot, name: (slot % 2 ? "Long-project-subsystem " : "新星云的历史标注 ") + slot,
        x: center.x + .39 * w * Math.cos(a), y: center.y + .36 * h * Math.sin(a), neb: { hue: 17 * slot },
      };
    });
    const labels = placeLabels(points, box, center, .46 * h, measure);
    assert(labels.length >= 4, "expected both sides at " + w);
    if (w >= 1240) assert.equal(labels.length, points.length);
    for (const [i, p] of labels.entries()) {
      assert.equal(p.neb.hue, points[p.slot].neb.hue);
      assert(p.w >= 44 && p.h >= 44 && p.w >= measure(p.title, p.font));
      assert(p.left >= box.left && p.left + p.w <= box.right);
      assert(p.top >= box.top && p.top + p.h <= box.bottom);
      for (const other of labels.slice(i + 1)) {
        assert(p.left >= other.left + other.w || p.left + p.w <= other.left ||
          p.top >= other.top + other.h || p.top + p.h <= other.top);
      }
    }
  }
});

test("placement ignores hidden and offscreen regions, keeping sparse leaders close to their stars", () => {
  const box = { left: 0, right: 1200, top: 0, bottom: 700 };
  const points = Array.from([300, 320, 540, 750], (y, slot) => ({
    x: 850, y, slot, count: slot === 2 ? 0 : 5, name: "section " + slot,
  }));
  const labels = placeLabels(points, box, {x: 600, y: 350}, 390, measure);
  assert.deepEqual(labels.map(p => p.slot), [0, 1]);
  assert(labels.every(p => Math.abs(p.pinY - p.y) < 60));
  assert.deepEqual(placeLabels(points, {...box, bottom: 48}, {}, 0, measure), []);
});

test("short titles retain distinct numeric suffixes and never cut a surrogate pair", () => {
  const a = fitName("星云🔭-language-project 1", 100, measure);
  const b = fitName("星云🔭-language-project 2", 100, measure);
  assert(a.endsWith(" 1") && b.endsWith(" 2"));
  assert.equal(a, "星云🔭…ct 1");
  assert.equal(fitName("天", 8, measure), "");
  assert.equal(fitName("星河", 15, measure), "…");
});

test("inline labels clear the binary, avoid dense patches, and keep keywords inside the view", () => {
  const keywords = nebulaKeywords({ name: "Lab", terms: ["lab", "", "实验", "检测", "第三条"] });
  assert.equal(keywords, "实验 · 检测");
  for (const [w, h] of [[1060, 640], [330, 530], [650, 260]]) {
    const bounds = { left: 120, top: 90, right: w + 120, bottom: h + 90 };
    const cx = 120 + w / 2, cy = 90 + h / 2;
    const blocked = (x, y, width, height) =>
      x < cx + 44 && x + width > cx - 44 && y < cy + 26 && y + height > cy - 26;
    const items = Array.from({ length: 22 }, (_, slot) => ({
      name: "超长星云名称中文测试💫 " + slot, count: 24 - slot, slot, keywords,
      x: cx + Math.cos(slot) * w / 4, y: cy + Math.sin(slot) * h / 4, rx: 34, ry: 28,
    }));
    const placed = placeInlineLabels(items, bounds, measure, blocked);
    assert.ok(placed.length >= 3);
    for (const [i, p] of placed.entries()) {
      assert.equal(p.side, "inline");
      assert.equal(Boolean(p.subLabel), w > 520 && h > 290);
      assert.ok(p.left >= bounds.left && p.left + p.w <= bounds.right);
      assert.ok(p.top >= bounds.top && p.top + p.h <= bounds.bottom);
      assert.ok(!blocked(p.left, p.top, p.w, p.h));
      assert.ok(p.w >= measure(p.title, p.font) + 12);
      assert.ok(placed.slice(i + 1).every(q => q.left >= p.left + p.w || q.left + q.w <= p.left ||
        q.top >= p.top + p.h || q.top + q.h <= p.top));
    }
    const item = items[0];
    const [before] = placeInlineLabels([item], bounds, measure, blocked);
    const stars = Array(30).fill({ visible: true, sx: before.left + before.w / 2,
      sy: before.top + before.h / 2, node: { kind: "entity" } });
    const [after] = placeInlineLabels([item], bounds, measure, blocked, stars);
    assert.notEqual(after.top, before.top);
  }
});

test("replay hides inactive clouds, future words and counts while retaining the original region hue", () => {
  const neb = {key: "a", name: "Next", hue: 0, x: 35, y: 10};
  const other = {key: "b", name: "Secret", hue: 311};
  const graph = projection([
    star("fact:1", 10, { nebulaTopic: "a", entities: ["First"] }),
    star("event:1", 12, { nebulaTopic: "a" }),
    star("fact:2", 90, { nebulaTopic: "a", entities: ["Next"] }),
    star("fact:3", 94, { nebulaTopic: "b", entities: ["Secret"] }),
  ], 30);
  const history = summarizeNebulae(graph, [neb, other]);
  assert.equal(history.length, 1);
  assert.equal(history[0].neb.hue, 0);
  assert.equal(history[0].name, "First");
  assert.equal(neb.name, "Next");
  assert.equal(neb.shownCount, 2);
  assert.equal(other.shownCount, 0);
  graph.asOfTs = null;
  graph.visibleKinds.delete("event");
  assert.deepEqual(summarizeNebulae(graph, [neb, other]).map(g => [g.name, g.count]), [["Next", 2], ["Secret", 1]]);
});

test("motion projects one frame, preserving pin and physics coordinates even if drawing fails", () => {
  const n = star("fact:p", 3, { x: 8, y: 6 });
  const g = projection([n]);
  g.cam = {x: 15, y: 20, scale: 2};
  const source = g.worldToScreen(n.x, n.y);
  g.flight = startFlight(g);
  g.cam = {x: 55, y: 26, scale: .5};
  Object.assign(n, {x: 23, y: -30, pinnedPos: true, fx: 23, fy: -30, vx: 3});
  const destination = {...n};
  assert.throws(() => paintFlight(g, 10, () => {
    assert.deepEqual(g.worldToScreen(n.x, n.y), source);
    throw new Error("paint");
  }), /paint/);
  assert.deepEqual(n, destination);
  paintFlight(g, 330, () => assert(n.x < destination.x && n.x > -48));
  paintFlight(g, 651, () => assert.equal(n.x, destination.x));
  assert.equal(g.flight, null);
  g.reducedMotion = true;
  assert.equal(startFlight(g), null);
  g.reducedMotion = false;
  g.physicsPaused = true;
  assert.equal(startFlight(g), null);
});

test("illumination uses only visible, same-zone provenance, including the ranked path beyond the decorative cap", () => {
  const a = star("fact:a", 1), b = star("fact:b", 1), hit = star("event:h", 1);
  const edges = [
    edge(a, hit, "evidence", "in"),
    edge(a, star("entity:e", 1), "has_entity", "out"),
    edge(a, b, "tag_affinity", "tag"),
    edge(a, hit, "reply_version", "version"),
    edge(b, hit, "evidence", "invisible"),
    { ...edge(b, hit, "evidence", "audit"), xray_only: true },
    edge(a, star("entity:other", 1, {zone: 1}), "has_entity", "foreign"),
    edge(b, star("entity:excluded", 1), "has_entity", "excluded"),
    ...[1,2,3].map(i => edge(a, star("entity:" + i, 1), "has_entity", "related" + i)),
  ];
  const hits = new Map([[hit.id, {rank:1}]]);
  const trace = searchTrace(edges, hits, new Set(["tag","related3","audit","version"]), e => e.id !== "invisible");
  assert.deepEqual([...trace.links.keys()], ["in", "out", "related1", "related3"]);
  assert(trace.links.get("in").reverse);
  assert(trace.nodes.get("event:h") < trace.nodes.get("fact:a"));
  assert(trace.nodes.get("fact:a") < trace.nodes.get("entity:e"));
  assert(!trace.nodes.has("fact:b"));
});

test("recency is bounded and never uses an edit that postdates the view", () => {
  assert.equal(activityLift({created_at: 200}, 100), 0);
  assert.equal(activityLift({created_at: 20, updated_at: 110}, 100), activityLift({created_at: 20}, 100));
  assert.equal(activityLift({created_at: 20, heat: 150}, 20), 1);
  assert(activityLift({created_at: 20}, 30) > activityLift({created_at: 20}, 864000));
});

test("14 local days count each raw turn once and deduplicate existing connections", () => {
  const epoch = (d,h=0) => +new Date(2026,10,d,h) / 1000;
  const end = epoch(10,17);
  const present = star("event:now", end), first = star("event:first", epoch(-3));
  const f = star("fact:a", epoch(8), {entities:["Visible"]});
  const b = star("fact:b", epoch(9), {entities:["Secondary"]});
  const invisible = star("fact:later", end + 5, {entities:["PrivateLater"]});
  const past = star("event:old", epoch(-3) - 1);
  const other = star("event:other", end, {zone:1});
  const entity = star("entity:local", epoch(6));
  const g = projection([present, first, f, b, invisible, past, other, entity], end);
  const by_node = Object.fromEntries(g.nodes.map(n => [n.id, n === b ? [1] : [0,1]]));
  g.atlas = {index:indexTopics({version:1, group_count:2, by_node}, g.nodes)};
  g.edges = [edge(f, first, "evidence", "a"), edge(f, first, "evidence", "copy"),
    edge(f, other, "evidence", "other"), edge(f, entity, "has_entity", "local"),
    edge(b, f, "fact_link", "unrelated"), edge(invisible, present, "evidence", "future")];
  const data = activityWindow(g);
  assert.equal(data.days.length, 14);
  assert.equal(data.days[0].events, 1);
  assert.equal(data.days.at(-1).events, 1);
  assert.equal(data.facts, 2);
  assert.equal(data.events, 2);
  assert.deepEqual(data.topics.map(t => [t.name, t.count]), [["Visible",2]]);
  assert.deepEqual(data.recent.map(r => [r.node.id,r.events.size,r.entities.size]), [["fact:a",1,1]]);
  g.visibleKinds.delete("event");
  assert.equal(activityWindow(g).events, 0);
  assert.equal(activityWindow(g).recent[0].events.size, 0);
  g.visibleKinds.delete("fact");
  assert.equal(activityWindow(g).recent.length, 0);
});

test("studio.css scopes all .topic-count rules under .active-topics so Topic View pills stay intact", () => {
  const __dirname = path.dirname(fileURLToPath(import.meta.url));
  const studioCss = fs.readFileSync(
    path.resolve(__dirname, "../src/hakimi_memory/inspector_ui/studio.css"),
    "utf8"
  );
  const stripped = studioCss.replace(/\/\*[\s\S]*?\*\//g, "");
  const topicCountLines = stripped
    .split("\n")
    .filter((line) => line.includes(".topic-count"));

  assert.ok(topicCountLines.length >= 5, "Expected scoped .active-topics .topic-count rules in studio.css");
  for (const line of topicCountLines) {
    const selectors = line.split("{")[0].split(",");
    for (const sel of selectors) {
      if (sel.includes(".topic-count")) {
        assert.match(
          sel,
          /\.active-topics\s+\.topic-count\b/,
          `Unscoped .topic-count selector in studio.css: ${sel.trim()}`
        );
      }
    }
  }
  assert.match(
    stripped,
    /\.overlay-tab-btn\s*\{[^}]*flex:\s*1\s+0\s+auto/,
    "Expected scrollable .overlay-tab-btn flex: 1 0 auto in studio.css"
  );
});
