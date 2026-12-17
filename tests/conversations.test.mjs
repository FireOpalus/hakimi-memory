/** Node-only tests for the private conversation directory and temporal graph. */
import assert from "node:assert/strict";
import test from "node:test";
import { conversationIndex } from "../src/hakimi_memory/inspector_ui/conversations.js";
import { ConstellationGraph } from "../src/hakimi_memory/inspector_ui/constellation.js";

function path(id, ...times) {
  return { id, order: "steps", turns: times.map((created_at, step) => ({
    id: id + step, created_at, step, linked: step !== 0,
  })) };
}

test("raw-only and single-turn conversations stay visible without episodes", () => {
  const all = conversationIndex([path("a", 1), path("b", 3, 5), path("c", 7)]);
  assert.deepEqual(all.sorted.map(p => p.id), ["c", "b", "a"]);
  assert.equal(all.byTurn.get("b1").i, 1);
  assert.equal(all.byTurn.get("b0").path, all.all.get("b"));
  assert.equal(all.byTurn.size, 4);
});

test("a time cutoff cannot create a new link through a hidden turn", () => {
  const data = [path("a", 1, 8, 3, 5), path("b", 12)];
  const early = conversationIndex(data, 4);
  assert.deepEqual(early.sorted.map(p => p.id), ["a"]);
  assert.deepEqual(early.all.get("a").turns.map(t => [t.id, t.linked]),
    [["a0", false], ["a2", false]]);
  assert.equal(early.all.get("a").latest, 3);
  assert.equal(conversationIndex(data).byTurn.get("a2").path.turns[2].linked, true);
});

test("a real break is retained on both sides of paging boundaries", () => {
  const raw = path("s", ...Array.from({ length: 513 }, (_, i) => i));
  raw.turns[16].linked = false;
  const { all, byTurn } = conversationIndex([raw]);
  assert.equal(all.get("s").turns.length, 513);
  assert.equal(byTurn.get("s512").i, 512);
  assert.equal(byTurn.get("s16").path.turns[16].linked, false);
});

test("archived neighbors are labeled as saved inputs even when replaying", () => {
  const raw = path("old", 1, 2, 3);
  for (const t of raw.turns) t.archive_only = true;
  const view = conversationIndex([raw], 2);
  assert.deepEqual(view.all.get("old").turns.map(t => [t.linked, t.archive_only]),
    [[false, true], [true, true]]);
});

test("a reply history stays accessible without consuming more turns or leaking across time", () => {
  const raw = path("m", 1, 4, 5);
  raw.turns[1].earlier_replies = [
    { id: "p1", created_at: 2, reply_step: 8 },
    { id: "p2", created_at: 3, reply_step: 9 },
  ];
  const current = conversationIndex([raw]);
  assert.equal(current.turnCount, 3);
  assert.equal(current.byTurn.size, 5);
  assert.equal(current.byTurn.get("p1"), current.byTurn.get("m1"));
  assert.equal(current.byTurn.get("p2").i, 1);
  const past = conversationIndex([raw], 3);
  assert.equal(past.turnCount, 2);
  assert.equal(past.byTurn.has("m1"), false);
  assert.equal(past.byTurn.has("m2"), false);
  const visible = past.all.get("m").turns[1];
  assert.equal(visible.id, "p2");
  assert.equal(visible.partial, true);
  assert.equal(visible.linked, false);
  assert.deepEqual(visible.earlier_replies.map(r => r.id), ["p1"]);
  assert.equal(raw.turns[1].earlier_replies.length, 2);
});

test("hiding the conversation layer hides its links and leaves evidence intact", () => {
  const nodes = ["conversation:a","event:1","event:2"].map((id, i) => ({
    id, kind: id.split(":")[0], valid_from: i === 2 ? 2 : 1,
  }));
  const edges = [0, 1].map(i => ({
    source: nodes[i].id, target: nodes[i+1].id, srcNode: nodes[i], dstNode: nodes[i+1],
    kind: i ? "next_turn" : "conversation_start", meta: { conversation_key: "a" },
  }));
  const graph = Object.assign(Object.create(ConstellationGraph.prototype), {
    nodes, edges, asOfTs: 0.999, visibleKinds: new Set(["event","conversation"]),
  });
  assert.equal(graph.getVisibleCounts().nodes, 0);
  graph.asOfTs = 1.5;
  assert.equal(graph.getVisibleCounts().edges, 1);
  assert.equal(graph.isEdgeVisible(edges[1]), false);
  graph.asOfTs = null;
  assert.equal(graph.getVisibleCounts().edges, 2);
  graph.visibleKinds.delete("conversation");
  assert.equal(graph.getVisibleCounts().nodes, 2);
  assert.equal(graph.getVisibleCounts().edges, 0);
  assert.equal(graph.isEdgeVisible(edges[1]), false);
});
