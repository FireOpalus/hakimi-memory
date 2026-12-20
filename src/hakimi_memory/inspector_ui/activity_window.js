/**
 * Overview, computed from the loaded projection. These are creation counts,
 * not read tracking. Never infer edges or include another zone's activity.
 */
import { el, formatInt } from "./utils.js";
import { nameTopics } from "./topic_map.js";

const dayLabel = d => (d.getMonth() + 1) + "/" + d.getDate();
const midnight = d => new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();

export function activityWindow(graph, length = 14) {
  const now = graph.asOfTs ?? graph.timeRange.now_ts;
  const end = new Date(now * 1000);
  // Calendar days in the user's time zone, even across daylight-saving time.
  const days = Array.from({ length }, (_, i) => {
    const date = new Date(end.getFullYear(), end.getMonth(), end.getDate() + i + 1 - length);
    return { date, label: dayLabel(date), events: 0, facts: 0 };
  });
  const buckets = new Map(days.map(d => [d.date.getTime(), d]));
  const index = graph.atlas?.index;
  const topics = new Map(), facts = new Map();
  const visible = node => node.zone === 2 && graph.isNodeVisible(node) && node.created_at <= now;
  for (const n of graph.nodes) {
    if ((n.kind !== "fact" && n.kind !== "event") || !visible(n)) continue;
    const date = new Date(n.created_at * 1000);
    const day = buckets.get(midnight(date));
    if (!day) continue;
    if (n.kind === "fact") {
      day.facts++;
      facts.set(n.id, { node: n, day: day.label, events: new Set(), entities: new Set() });
    } else {
      day.events++;
      // An event can have several memberships. Count its home topic once.
      const home = index?.byNode.get(n.id)?.[0];
      if (Number.isInteger(home?.slot)) topics.set(home, (topics.get(home) || 0) + 1);
    }
  }

  const groups = (index?.groups || []).filter(g => Number.isInteger(g.slot)).map(g => ({
    key: g.key, slot: g.slot, hue: g.hue, facts: g.facts, count: topics.get(g) || 0,
  }));
  nameTopics(groups, n => visible(n) && graph.getNodeTemporalState(n).activeAtTime);
  groups.sort((a, b) => b.count - a.count || a.slot - b.slot);

  for (const edge of graph.edges) {
    const row = facts.get(edge.source);
    const target = edge.dstNode;
    if (!row || edge.xray_only || !target || !visible(target) || !graph.isEdgeVisible(edge)) continue;
    if (edge.kind === "evidence" && target.kind === "event") row.events.add(target.id);
    if (edge.kind === "has_entity" && target.kind === "entity") row.entities.add(target.id);
  }
  if (
    graph.dataTier === "galaxy" &&
    graph.deferredTelemetry &&
    graph.domainView !== "world" &&
    graph.visibleKinds?.has?.("event") &&
    !graph.onlyIssues &&
    !graph.atlas?.focus
  ) {
    const births = Array.isArray(graph.deferredTelemetry.event_births)
      ? graph.deferredTelemetry.event_births
      : [];
    for (let i = 0; i < births.length; i += 1) {
      const b = Number(births[i]);
      if (!Number.isFinite(b) || b > now) continue;
      const day = buckets.get(midnight(new Date(b * 1000)));
      if (day) day.events += 1;
    }
    const ke = Array.isArray(graph.deferredTelemetry.kept_to_event_edges)
      ? graph.deferredTelemetry.kept_to_event_edges
      : [];
    for (let k = 0; k < ke.length; k += 1) {
      const [keptId, ie, flags] = ke[k];
      if (flags & 4) continue;
      const row = facts.get(keptId);
      if (!row || ie < 0 || ie >= births.length) continue;
      const b = Number(births[ie]);
      if (Number.isFinite(b) && b <= now) row.events.add(`deferred:${ie}`);
    }
  }
  const recent = [...facts.values()]
    .filter(row => row.events.size + row.entities.size > 0)
    .sort((a, b) => b.node.created_at - a.node.created_at);
  return {
    days, topics: groups.filter(g => g.count).slice(0, 4), recent: recent.slice(0, 3),
    events: days.reduce((sum, day) => sum + day.events, 0), facts: facts.size,
  };
}

function growth(data) {
  const max = Math.max(1, ...data.days.flatMap(d => [d.events, d.facts]));
  const meter = (cls, n) => el("i", {
    className: cls, style: { height: (n ? Math.max(2, 100 * n / max) : 0) + "%" },
  });
  const totals = () => "原话 " + formatInt(data.events) + "　事实 " + formatInt(data.facts);
  const detail = el("span", { text: totals() });
  const bars = el("ol", { "aria-label": "每天新增的原话和事实", className: "growth-chart" });
  for (const day of data.days) {
    const label = day.label + "　原话 " + formatInt(day.events) + "　事实 " + formatInt(day.facts);
    const show = () => { detail.textContent = label; };
    const reset = () => { detail.textContent = totals(); };
    bars.append(el("li", { onPointerenter: show, onPointerleave: reset },
      el("button", { type: "button", "aria-label": label, onFocus: show, onClick: show, onBlur: reset },
        meter("count-events", day.events), meter("count-facts", day.facts))));
  }
  return el("section", { className: "growth" },
    el("header", null, el("strong", { text: "每日新增" }), detail),
    bars,
    el("footer", null, el("time", { text: data.days[0].label }),
      el("span", null, el("i", { className: "count-events" }), "原话", el("i", { className: "count-facts" }), "事实"),
      el("time", { text: data.days.at(-1).label })));
}

export function renderActivity(graph, openFact) {
  const data = activityWindow(graph);
  const topics = el("section", { className: "active-topics" },
    el("header", null, el("strong", { text: "活跃话题" }), "按新增原话"));
  const empty = text => el("p", { className: "secondary text-sm", text });
  if (!data.topics.length) topics.append(empty("当前范围内没有已分组的原话"));
  for (const group of data.topics) {
    const row = el("div", { className: "topic-count" },
      el("span", { text: group.name, title: group.name }),
      el("div", null, el("i", { style: { width: 100 * group.count / data.topics[0].count + "%" } })),
      el("b", { text: formatInt(group.count) }));
    row.style.setProperty("--topic-hue", group.hue);
    topics.append(row);
  }
  const recent = el("section", { className: "recent-links" },
    el("header", null, el("strong", { text: "新事实的关联" }), "查看星图"));
  if (!data.recent.length) recent.append(empty("当前范围内没有关联原话或实体的新事实"));
  for (const { node, day, entities, events } of data.recent) {
    recent.append(el("button", { type: "button", onClick: () => openFact(node.raw_id) },
      el("time", { text: day }), el("span", { text: node.label || "语义事实" }),
      el("small", { text: events.size + " 原话 · " + entities.size + " 实体" })));
  }
  return el("div", { className: "activity-window" }, growth(data), topics, recent);
}
