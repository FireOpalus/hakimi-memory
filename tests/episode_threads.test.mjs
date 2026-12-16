/** Run with node --test tests/episode_threads.test.mjs. No browser or private data required. */
import assert from "node:assert/strict";
import test from "node:test";

import { ConstellationGraph } from "../src/hakimi_memory/inspector_ui/constellation.js";
import { episodeIndex } from "../src/hakimi_memory/inspector_ui/episode_threads.js";

function segment(episode_id, relation, ...times) {
  return {
    episode_id, relation,
    turns: times.map(created_at => ({ id: episode_id + created_at, created_at })),
  };
}

test("selecting a mixed archive does not transitively include unrelated conversations", () => {
  const paths = [
    { id: "a", segments: [segment("1", null, 1), segment("2", "ordered", 2)] },
    { id: "b", segments: [segment("2", null, 3), segment("3", "shared", 4)] },
    { id: "local", segments: [segment("1", null, 5)] },
  ];
  const index = episodeIndex(paths);
  assert.deepEqual(index.byEpisode.get("1").map(p => p.id), ["a", "local"]);
  assert.deepEqual(index.byEpisode.get("2").map(p => p.id), ["b", "a"]);
  assert.deepEqual(index.spanning.map(p => p.id), ["b", "a"]);
  assert.deepEqual(index.all.get("a").segments.flatMap(s => s.turns.map(t => t.id)), ["11", "22"]);
});

test("returning to the same archive keeps the separate runs and counts it only once", () => {
  const parts = [segment("1", null, 1, 2), segment("2", "shared", 3), segment("1", "shared", 4)];
  const { all, byEpisode } = episodeIndex([{ id: "a", segments: parts }]);
  assert.equal(byEpisode.get("1").length, 1);
  assert.equal(all.get("a").episodes.size, 2);
  assert.deepEqual(all.get("a").segments.map(s => s.offset), [0, 2, 3]);
  assert.equal(all.get("a").count, 4);
});

test("time travel trims individual turns and does not invent a bridge across hidden segments", () => {
  const paths = [{ id: "a", segments: [
    segment("1", null, 100, 101), segment("2", "shared", 140), segment("3", "ordered", 120),
  ] }];
  const past = episodeIndex(paths, 100);
  assert.equal(past.spanning.length, 0);
  assert.equal(past.all.get("a").count, 1);
  const cutoff = episodeIndex(paths, 120);
  assert.equal(cutoff.byEpisode.has("2"), false);
  assert.equal(cutoff.spanning[0].segments[1].relation, "hidden");
  assert.equal(episodeIndex(paths).spanning[0].segments[2].relation, "ordered");
  assert.equal(episodeIndex(paths, 99).all.size, 0);
});

test("edge hit targets and visible counts use the same membership cutoff", () => {
  const nodes = ["a", "b"].map(id => ({ id, kind: "episode", valid_from: 1 }));
  const edge = {
    kind: "episode_thread", source: "a", target: "b", srcNode: nodes[0], dstNode: nodes[1],
    meta: { threads: { early: 10, late: 20 } },
  };
  const graph = Object.assign(Object.create(ConstellationGraph.prototype), {
    nodes, edges: [edge], asOfTs: 9.99, visibleKinds: new Set(["episode"]),
  });
  assert.equal(graph.isEdgeVisible(edge), false);
  assert.equal(graph.getVisibleCounts().edges, 0);
  graph.asOfTs = 10;
  assert.deepEqual(graph.visibleThreadIds(edge), ["early"]);
  assert.equal(graph.getVisibleCounts().edges, 1);
  graph.asOfTs = null;
  assert.deepEqual(graph.visibleThreadIds(edge), ["early", "late"]);
  graph.visibleKinds.clear();
  assert.equal(graph.isEdgeVisible(edge), false);
  assert.equal(graph.getVisibleCounts().edges, 0);
});

test("picking a dashed bend follows its actual curve", () => {
  const edge = { directed: false };
  const seg = { x0: 0, y0: 0, cx: 100, cy: 60, x1: 200, y1: 0 };
  const graph = Object.assign(Object.create(ConstellationGraph.prototype), {
    cam: { x: 0, y: 0, scale: 1 }, threadLines: [{ edge, seg }],
  });
  assert.equal(graph._hitTestThread(100, 30), edge);
  assert.equal(graph._hitTestThread(100, 0), null);
});
