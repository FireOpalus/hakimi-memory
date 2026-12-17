import assert from "node:assert/strict";
import test from "node:test";
import { ConstellationGraph } from "../src/hakimi_memory/inspector_ui/constellation.js";
import { captionPositions } from "../src/hakimi_memory/inspector_ui/topic_hud.js";
import {
  TopicAtlas, citationFlows, indexTopics, nameTopics, packTopics, visibleTopics,
} from "../src/hakimi_memory/inspector_ui/topic_map.js";

function chart() {
  const by_node = {
    "fact:a": [0], "fact:b": [1], "entity:hub": [1, 0],
    "event:1": [0], "event:2": [1], "event:3": [1, 0], "event:4": [1],
    "event:old": [1], "conversation:c": [1], "session:g": [0],
  };
  const nodes = [...Object.keys(by_node), "note:nil"].map(id => {
    const [kind, raw_id] = id.split(":");
    return { id, kind, raw_id, label: id, zone: kind === "session" ? 1 : 2,
      degree: 2, is_active: true, valid_from: id === "event:4" || id === "fact:b" ? 9 : 3,
      entities: id === "fact:a" ? ["Studio", "Global"] : ["Future", "Global"],
      meta: kind === "event" ? {conversation_key:"c", conversation_index:Number(raw_id) || 1} : {},
    };
  });
  const edges = [
    ["fact:a", "entity:hub", "has_entity"], ["fact:b", "entity:hub", "has_entity"],
    ["conversation:c", "event:1", "conversation_start"], ["event:1","event:2","next_turn"],
    ["event:2","event:3","next_turn"], ["event:2","event:old","reply_version"],
    ["fact:b","event:1","evidence"], ["fact:a","event:2","evidence"],
    ["conversation:c", "event:4", "conversation_start"],
  ].map(([source, target, kind], i) => ({
    source, target, kind, id:"e"+i, meta:kind === "next_turn" ? {conversation_key:"c"} : {},
  }));
  return { nodes, edges, topic_map: { version:1, group_count:2, by_node } };
}

function mockGraph() {
  return Object.assign(Object.create(ConstellationGraph.prototype), {
    atlas: new TopicAtlas(), nodes: [], nodeById: new Map(), edges: [], adjacency: new Map(),
    visibleKinds: new Set(["fact","entity","conversation","event","session","note"]),
    asOfTs: null, selectedId: null, hoveredId: null, hoveredEdge: null,
    width: 1240, height: 720, autoFit: true, physicsPaused: false, reducedMotion: true,
    cam:{ x:0,y:0,scale:1 }, callbacks:{}, viewportInsets:{top:70,right:10,bottom:90,left:45},
    _requestRender() {},
  });
}

test("one star has one home and can be found via its secondary topic; sessions stay separate", () => {
  const { nodes, edges, topic_map } = chart();
  const index = indexTopics(topic_map, nodes);
  nameTopics(index.groups, n => n.valid_from <= 4);
  const a = index.byNode.get("fact:a")[0];
  const b = index.byNode.get("fact:b")[0];
  assert(!b.name.includes("Future"));
  assert.equal(index.byNode.get("session:g")[0].name, "群聊会话");
  assert.equal(index.byNode.get("note:nil")[0].name, "未归类");
  assert(!a.members.has("session:g"));
  assert(a.members.has("event:3") && b.members.has("event:3"));
  visibleTopics(index, () => true);
  assert.equal(index.groups.reduce((sum, g) => sum + g.visible, 0), nodes.length);
  assert.equal(a.total - a.visible, 2);
  assert.equal(citationFlows(index, edges, () => true).get(a).get(b), 2);
  assert.equal(citationFlows(index, edges, e => e.source !== "fact:b").get(a).get(b), 1);
  assert.equal(citationFlows(index, edges, () => false).size, 0);
  assert.equal(indexTopics({version:1,group_count:0,by_node:{}}, nodes),null);
});

test("permuting fitted classes or hiding future labels cannot rename a stable group ID", () => {
  const { nodes, topic_map } = chart();
  const first = indexTopics(topic_map,nodes);
  packTopics(first.groups, 1.5);
  for (const key of Object.keys(topic_map.by_node)) {
    topic_map.by_node[key] = topic_map.by_node[key].map(i => 1-i);
  }
  const next = indexTopics(topic_map,nodes.slice().reverse(),first);
  for (const n of nodes) {
    const before = first.byNode.get(n.id)[0], after = next.byNode.get(n.id)[0];
    assert.equal(before.key, after.key);
    assert.equal(before.hue, after.hue);
    assert.equal(before.place, after.place);
  }
  assert.equal(packTopics(next.groups, 1.5), false);
  nameTopics(next.groups, () => true);
  assert.equal(next.byNode.get("fact:a")[0].name, "Studio");
  nameTopics(next.groups, n => n.valid_from <= 6);
  assert(!next.groups.some(g => g.terms.includes("Future")));
});

test("two layouts preserve independent pins, recover a focused cross-topic turn and clear on logout", () => {
  const graph = mockGraph(), input = chart();
  const original = JSON.stringify(input);
  graph.setData({ ...input, topic_map:null }, { preservePositions:false });
  const orbit = graph.nodeById.get("fact:a");
  Object.assign(orbit, {pinnedPos:true, fx:71, fy:29, x:71, y:29});
  graph.setData(input, { topics:true, preservePositions:true });
  const topic = graph.nodeById.get("fact:a");
  assert.equal(topic.pinnedPos,false);
  const key = topic.topicHome;
  Object.assign(topic, {pinnedPos:true, fx:212, fy:21, x:212, y:21});
  graph.setTopicView(false);
  assert.equal(topic.x,71);
  assert.equal(topic.pinnedPos,true);
  graph.setTopicView(true);
  assert.equal(topic.x,212);
  graph.setTopicView(true, key);
  assert.equal(graph.atlas.focus.key,key);
  assert.equal(graph.getVisibleCounts().nodes,4);
  graph.setData(input, {preservePositions:true});
  assert.equal(graph.atlas.focus.key,key);
  graph.setAsOfTimestamp(6);
  graph.selectNode("event:1",{fly:false});
  const visible = id => graph.isNodeVisible(graph.nodeById.get(id));
  assert(visible("event:2") && visible("conversation:c") && visible("event:old"));
  assert(!visible("event:4") && !visible("fact:b") && !visible("session:g"));
  assert.equal(graph.edges.length, input.edges.length);
  assert(!graph.adjacency.get("event:3").has("event:4"));
  graph.setAsOfTimestamp(null);
  assert(visible("fact:b") && visible("event:4"));
  graph.clearSelection();
  assert(!visible("event:4") && !visible("fact:b"));
  graph.setTopicView(true);
  assert.equal(graph.getVisibleCounts().nodes,input.nodes.length);
  assert.equal(graph.nodeById.get("fact:a").x,212);
  assert.equal(JSON.stringify(input),original);
  graph.atlas.refresh(graph);
  assert(graph.atlas.flows.size > 0);
  graph.setData({nodes:[],edges:[]},{preservePositions:false});
  assert(!graph.atlas.index && !graph.atlas.enabled && graph.atlas.saved.size === 0);
  assert(!graph.atlas.flows && !graph.atlas.trace && graph.atlas.context.size === 0);
});

test("topic view obeys layer and history filters, including the reader's current evidence", () => {
  const graph = mockGraph(), input=chart();
  graph.setData(input,{preservePositions:false,topics:true});
  graph.setTopicView(true, graph.nodeById.get("fact:b").topicHome);
  graph.selectNode("conversation:c",{fly:false});
  graph.setEpisodeFocus({raw:true,current:"event:2",nodes:new Set(["conversation:c","event:1","event:2"])});
  assert(graph.atlas.contains("fact:a"));
  const edge = graph.edges.find(e => e.kind==="next_turn");
  assert(graph.isEdgeVisible(edge));
  graph.setVisibleKinds(new Set(["event","fact"]));
  assert(!graph.isEdgeVisible(edge));
  graph.setVisibleKinds(new Set(["conversation","event","fact"]));
  assert(graph.isEdgeVisible(edge));
  graph.setAsOfTimestamp(1);
  assert.equal(graph.getVisibleCounts().nodes,0);
  assert(!graph.isEdgeVisible(edge));
  graph.setAsOfTimestamp(null);
  graph.clearSelection();
  graph.setTopicView(false);
  assert(!graph.atlas.enabled && !graph.atlas.focus);
});

test("the fitted topic disks and their caption hit targets do not overlap on wide or narrow screens", () => {
  const groups = [603,559,386,361,345,288,202,166,116,71,8,4].map(length => ({primary: {length}}));
  for (const [w,h] of [[320,320],[393,570],[730,210],[768,770],[1230,615],[1880,850]]) {
    packTopics(groups,w/h);
    const disks = groups.map(g => g.place);
    for (const [i,a] of disks.entries()) {
      for (const b of disks.slice(i+1)) assert(Math.hypot(a.x-b.x, a.y-b.y) > a.r+b.r);
    }
    const sx = Math.max(...disks.map(p => Math.abs(p.x)+p.r));
    const sy = Math.max(...disks.map(p => Math.abs(p.y)+p.r));
    const k = Math.min((w-50)/(sx*2),(h-60)/(sy*2));
    const points = disks.map((p,i) => ({ x:w/2+p.x*k, y:h/2+p.y*k, r:p.r*k, btn:i, w:w<750 ? 78 : 122 }));
    const captions = captionPositions(points,{top:0,left:0,right:w,bottom:h});
    assert(captions.length>=10);
    for (const [i,a] of captions.entries()) {
      assert(a.x>=a.w/2-1 && a.x<=w-a.w/2+1 && a.y>=14 && a.y<=h-14);
      for (const b of captions.slice(i+1)) {
        assert(Math.abs(a.x-b.x)>=(a.w+b.w)/2 || Math.abs(a.y-b.y)>=29);
      }
    }
  }
});
