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

test("Plan A topic_map sync: homed self_fact joins target topic group, independent/legacy stays in selfGroup, and empty selfGroup is omitted", () => {
  const { nodes: baseNodes, topic_map } = chart();

  // Case 1: Mixed homed + independent + unresolved + legacy no-meta self_fact nodes
  const mixedNodes = [
    ...baseNodes,
    {
      id: "self:homed_0",
      kind: "self_fact",
      zone: "self",
      label: "归巢到话题 0",
      entities: ["UnrelatedSelfTerm"],
      meta: { homing_mode: "homed", primary_topic_id: 0, secondary_topic_id: 1, topic_affinity_score: 0.75 },
    },
    {
      id: "self:ind_1",
      kind: "self_fact",
      zone: "self",
      label: "独立自身记忆",
      meta: { homing_mode: "independent", primary_topic_id: 0 },
    },
    {
      id: "self:unresolved",
      kind: "self_fact",
      zone: "self",
      label: "无效话题索引回退",
      meta: { homing_mode: "homed", primary_topic_id: 99 },
    },
    {
      id: "self:legacy",
      kind: "self_fact",
      zone: "self",
      label: "旧版无元数据",
      meta: {},
    },
  ];

  const mixedIdx = indexTopics(topic_map, mixedNodes);
  nameTopics(mixedIdx.groups, () => true);
  const g0 = mixedIdx.byNode.get("fact:a")[0];
  const g1 = mixedIdx.byNode.get("fact:b")[0];
  const selfGroup = mixedIdx.byKey.get("self");
  assert(selfGroup, "selfGroup should exist when independent/unresolved/legacy self_fact nodes exist");

  // Homed self_fact joins topic 0 as primary and topic 1 as secondary, without polluting facts used for naming
  const homedGroups = mixedIdx.byNode.get("self:homed_0");
  assert.equal(homedGroups.length, 2);
  assert.equal(homedGroups[0], g0);
  assert.equal(homedGroups[1], g1);
  assert(g0.members.has("self:homed_0"));
  assert(g1.members.has("self:homed_0"));
  assert(!selfGroup.members.has("self:homed_0"));
  assert(!g0.facts.some((f) => f.id === "self:homed_0"), "homed self_fact must not pollute Zone-2 fact naming list");

  // Independent, unresolved, and legacy self_fact stay in selfGroup
  for (const sid of ["self:ind_1", "self:unresolved", "self:legacy"]) {
    assert.equal(mixedIdx.byNode.get(sid)[0], selfGroup, `${sid} should stay in selfGroup`);
  }
  assert.equal(selfGroup.primary.length, 3);

  // Case 2: When ALL self_fact nodes are homed, empty selfGroup is omitted cleanly
  const allHomedNodes = [
    ...baseNodes,
    {
      id: "self:only_homed",
      kind: "self_fact",
      zone: "self",
      label: "全部归巢",
      meta: { homing_mode: "homed", primary_topic_id: 1 },
    },
  ];
  const allHomedIdx = indexTopics(topic_map, allHomedNodes);
  assert.equal(allHomedIdx.byKey.get("self"), undefined, "empty selfGroup must be omitted when all self_fact are homed");
  assert.equal(allHomedIdx.byNode.get("self:only_homed")[0], allHomedIdx.byNode.get("fact:b")[0]);
});

test("semantic Self clusters produce distinct named Topic Atlas disks while homed join Zone-2 and legacy/self_general stay in selfGroup", () => {
  const { nodes: baseNodes, topic_map } = chart();
  const nodes = [
    ...baseNodes,
    {
      id: "self:homed_z2",
      kind: "self_fact",
      zone: "self",
      label: "归巢到 Studio 话题",
      source: "bilibili_surf",
      meta: { homing_mode: "homed", primary_topic_id: 0, secondary_topic_id: 1 },
    },
    {
      id: "self:esports_1",
      kind: "self_fact",
      zone: "self",
      label: "LPL 季后赛",
      source: "bilibili_surf",
      meta: {
        homing_mode: "independent",
        self_cluster_id: "self_topic_0",
        self_cluster_label: "LPL · 电竞",
        self_cluster_terms: ["LPL", "BLG", "Faker", "MSI", "ExtraTerm5"],
      },
    },
    {
      id: "self:esports_2",
      kind: "self_fact",
      zone: "self",
      label: "BLG 团战复盘",
      source: "bilibili_surf",
      meta: {
        homing_mode: "independent",
        self_cluster_id: "self_topic_0",
        self_cluster_label: "LPL · 电竞",
        self_cluster_terms: ["LPL", "BLG"],
      },
    },
    {
      id: "self:ai_1",
      kind: "self_fact",
      zone: "self",
      label: "GPT-6.3 新特性",
      source: "bilibili_surf",
      meta: {
        homing_mode: "independent",
        self_cluster_id: "self_topic_1",
        self_cluster_label: "GPT-6.3 · DeepSeek",
        self_cluster_terms: ["GPT-6.3", "DeepSeek"],
      },
    },
    {
      id: "self:unlabeled_sem",
      kind: "self_fact",
      zone: "self",
      label: "无标签语义簇",
      source: "bilibili_surf",
      meta: {
        homing_mode: "independent",
        self_cluster_id: "self_topic_2",
        self_cluster_label: "",
        self_cluster_terms: [],
      },
    },
    {
      id: "self:general_tagged",
      kind: "self_fact",
      zone: "self",
      label: "常规自身随笔",
      source: "bilibili_surf",
      meta: {
        homing_mode: "independent",
        self_cluster_id: "self_general",
        self_cluster_label: "哈基米自身记忆",
      },
    },
    {
      id: "self:legacy_no_cluster",
      kind: "self_fact",
      zone: "self",
      label: "旧版无聚类字段",
      source: "minecraft",
      meta: {},
    },
  ];

  const first = indexTopics(topic_map, nodes);
  assert(first, "indexTopics should succeed");
  packTopics(first.groups, 1.5);
  nameTopics(first.groups, () => true);

  // Homed self_fact joins Zone-2 topic 0 (and secondary 1) without polluting Zone-2 topic names
  const g0 = first.byNode.get("fact:a")[0];
  const g1 = first.byNode.get("fact:b")[0];
  assert.equal(g0.name, "Studio");
  assert.equal(g1.name, "Future");
  assert.equal(first.byNode.get("self:homed_z2")[0], g0);
  assert.equal(first.byNode.get("self:homed_z2")[1], g1);

  // Distinct semantic Self topic disks exist with semantic names, capped terms, and distinct Self hues
  const esportsDisk = first.byKey.get("self:topic_0");
  const aiDisk = first.byKey.get("self:topic_1");
  const unlabeledDisk = first.byKey.get("self:topic_2");
  const selfFallback = first.byKey.get("self");
  assert(esportsDisk && aiDisk && unlabeledDisk && selfFallback, "expected 3 semantic Self disks + 1 fallback selfGroup");
  assert.equal(esportsDisk.isSelfSemanticGroup, true);
  assert.equal(esportsDisk.name, "LPL · 电竞");
  assert.deepEqual(esportsDisk.terms, ["LPL", "BLG", "Faker", "MSI"]);
  assert.equal(esportsDisk.highlights.size, 0);
  assert.equal(esportsDisk.primary.length, 2);

  assert.equal(aiDisk.isSelfSemanticGroup, true);
  assert.equal(aiDisk.name, "GPT-6.3 · DeepSeek");
  assert.deepEqual(aiDisk.terms, ["GPT-6.3", "DeepSeek"]);
  assert.notEqual(esportsDisk.hue, aiDisk.hue);

  // Empty label semantic cluster falls back cleanly to "自身记忆" (NEVER overwritten with "话题 N")
  assert.equal(unlabeledDisk.name, "自身记忆");
  assert.deepEqual(unlabeledDisk.terms, []);

  // self_general and legacy nodes stay in selfGroup ("self")
  assert.equal(first.byNode.get("self:general_tagged")[0], selfFallback);
  assert.equal(first.byNode.get("self:legacy_no_cluster")[0], selfFallback);
  assert.equal(selfFallback.primary.length, 2);
  assert.equal(selfFallback.name, "自身记忆");

  // During historical playback (eligible=false for all facts), semantic Self disk names remain intact
  nameTopics(first.groups, () => false);
  assert.equal(esportsDisk.name, "LPL · 电竞");
  assert.equal(aiDisk.name, "GPT-6.3 · DeepSeek");
  assert.equal(unlabeledDisk.name, "自身记忆");

  // Also ensure nebula_labels playback shape (`{ neb: { isSelfNebula: true, name, terms } }`) stays protected
  const nebulaPlaybackItem = {
    neb: { key: "self:topic_0", isSelfNebula: true, name: "LPL · 电竞", terms: ["LPL", "BLG"] },
    slot: 4,
    name: "LPL · 电竞",
    facts: [],
  };
  nameTopics([nebulaPlaybackItem], () => false);
  assert.equal(nebulaPlaybackItem.name, "LPL · 电竞");
  assert.deepEqual(nebulaPlaybackItem.terms, ["LPL", "BLG"]);

  // Refresh with reversed node order preserves semantic Self disk key, hue, and packed placement
  const next = indexTopics(topic_map, nodes.slice().reverse(), first);
  for (const key of ["self:topic_0", "self:topic_1", "self:topic_2", "self"]) {
    const before = first.byKey.get(key);
    const after = next.byKey.get(key);
    assert(after, `missing ${key} after refresh`);
    assert.equal(after.hue, before.hue, `hue drifted on ${key}`);
    assert.equal(after.place, before.place, `place drifted on ${key}`);
  }

  // All disks pack with zero overlap
  const disks = first.groups.map((g) => g.place);
  for (let i = 0; i < disks.length; i += 1) {
    for (let j = i + 1; j < disks.length; j += 1) {
      assert(Math.hypot(disks[i].x - disks[j].x, disks[i].y - disks[j].y) > disks[i].r + disks[j].r);
    }
  }
});
