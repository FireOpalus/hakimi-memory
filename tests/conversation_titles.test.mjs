/** Fast unit tests for frontend whole-conversation title synthesis & replay cutoff safety. */
import assert from "node:assert/strict";
import test from "node:test";
import { synthesizeConversationTitle } from "../src/hakimi_memory/inspector_ui/conversations.js";

function makeGraph(nodes, edges = []) {
  return {
    nodeById: new Map(nodes.map(n => [n.id, n])),
    edges,
  };
}

test("synthesizes from cited facts and strips boilerplate date prefixes", () => {
  const nodes = [
    { id: "event:e1", raw_id: "e1", kind: "event", label: "/swarm 先测一下", text: "/swarm 先测一下" },
    { id: "event:e2", raw_id: "e2", kind: "event", label: "继续吧", text: "继续吧" },
    {
      id: "fact:f1",
      kind: "fact",
      label: "2026年12月19日，应用户要求上线 Zone K 独立知识舱与双生黑洞星海，验证全绿",
      category: "milestone",
      heat: 8,
      is_active: true,
      valid_from: 50,
      created_at: 50,
      entities: ["hakimi-memory"],
    },
  ];
  const edges = [{ kind: "evidence", source: "fact:f1", target: "event:e1" }];
  const path = {
    id: "c1",
    source_badge: "[AGY]",
    turns: [{ id: "e1", created_at: 10 }, { id: "e2", created_at: 20 }],
  };
  const title = synthesizeConversationTitle(path, makeGraph(nodes, edges), null);
  assert(!title.includes("/swarm"));
  assert(!title.includes("2026年"));
  assert(!title.includes("应用户要求"));
  assert(title.includes("Zone K"));
  assert(title.length <= 22);
});

test("skips slash-only and confirmation turns across unarchived multi-turn conversations", () => {
  const nodes = [
    { id: "event:t0", raw_id: "t0", kind: "event", label: "/swarm 先测一下", text: "/swarm 先测一下", tags: ["hakimi-memory"] },
    {
      id: "event:t1",
      raw_id: "t1",
      kind: "event",
      label: "可以把浏览器操作功能的模型换成helium吗",
      text: "可以把浏览器操作功能的模型换成helium吗",
      tags: ["dialogue"],
    },
    { id: "event:t2", raw_id: "t2", kind: "event", label: "可以，推送上线吧", text: "可以，推送上线吧", tags: ["dialogue"] },
  ];
  const path = {
    id: "c2",
    source_badge: "[AGY]",
    turns: [
      { id: "t0", created_at: 10 },
      { id: "t1", created_at: 20 },
      { id: "t2", created_at: 30 },
    ],
  };
  const title = synthesizeConversationTitle(path, makeGraph(nodes), null);
  assert(!title.includes("/swarm"));
  assert(title.toLowerCase().includes("helium"));
  assert(title.length <= 22);
});

test("respects temporal cutoff without leaking future turns, future facts, or full stored title", () => {
  const nodes = [
    { id: "event:a1", raw_id: "a1", kind: "event", label: "梳理论文第四章公式", text: "帮我梳理论文第四章公式" },
    { id: "event:a2", raw_id: "a2", kind: "event", label: "FutureSecretProject 部署", text: "FutureSecretProject 部署" },
    {
      id: "fact:future",
      kind: "fact",
      label: "FutureSecretProject 全栈上线",
      category: "milestone",
      heat: 10,
      is_active: true,
      valid_from: 90,
      created_at: 90,
      entities: ["FutureSecretProject"],
    },
  ];
  const edges = [{ kind: "evidence", source: "fact:future", target: "event:a2" }];
  const path = {
    id: "c3",
    title: "FutureSecretProject 全栈上线",
    source_badge: "[AGY]",
    turns: [{ id: "a1", created_at: 10 }, { id: "a2", created_at: 90 }],
  };

  // At cutoff=30, future turn, future fact, and live full title must NEVER leak!
  const earlyTitle = synthesizeConversationTitle(path, makeGraph(nodes, edges), 30);
  assert(!earlyTitle.includes("FutureSecretProject"));
  assert(earlyTitle.includes("论文第四章公式"));

  // In live mode (cutoff=null), backend-supplied title is used directly.
  const liveTitle = synthesizeConversationTitle(path, makeGraph(nodes, edges), null);
  assert.equal(liveTitle, "FutureSecretProject 全栈上线");
});
