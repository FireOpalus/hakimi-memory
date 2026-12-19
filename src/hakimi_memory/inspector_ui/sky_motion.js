/** Short, reversible presentation effects. No new facts or graph edges. */

// Keep the old screen coordinates, never the old layout's pins or velocities.
export function startFlight(graph) {
  if (graph.reducedMotion || graph.physicsPaused || !graph.nodes.length) return null;
  const points = [];
  for (const n of graph.nodes) {
    if (!graph.isNodeVisible(n)) continue;
    const p = graph.worldToScreen(n.x, n.y);
    points.push({ node: n, fromX: p.x, fromY: p.y });
  }
  return { points, start: null };
}

// Only project during the synchronous canvas paint. Physics, hit testing,
// refresh and saved positions always see the real destination coordinates.
export function paintFlight(graph, now, paint) {
  const flight = graph.flight;
  if (!flight || graph.reducedMotion || graph.physicsPaused) {
    graph.flight = null;
    return paint();
  }
  flight.start ??= now;
  const fraction = Math.min(1, (now - flight.start) / 640);
  if (fraction >= 1) {
    graph.flight = null;
    return paint();
  }
  const ease = fraction * fraction * (3 - 2 * fraction);
  const cam = graph.cam, core = graph.galaxyState?.core?.coreIds;
  for (const p of flight.points) {
    const n = p.node;
    if (core?.has(n.id)) continue;
    p.x = n.x;
    p.y = n.y;
    n.x += ((p.fromX - cam.x) / cam.scale - n.x) * (1 - ease);
    n.y += ((p.fromY - cam.y) / cam.scale - n.y) * (1 - ease);
  }
  try {
    return paint();
  } finally {
    for (const p of flight.points) {
      if (core?.has(p.node.id)) continue;
      p.node.x = p.x;
      p.node.y = p.y;
    }
  }
}

// Distinguish actual ranked paths from adjacent evidence/mentions. A search
// hit is *not* a new edge. In particular, never light up tag similarity,
// reply versions, unrelated sessions or X-ray overlays as evidence.
export function searchTrace(edges, hits, pathIds, visible) {
  const links = new Map(), nodes = new Map(), facts = new Set();
  const top = new Set([...hits].sort((a, b) => a[1].rank - b[1].rank).slice(0, 3).map(([id]) => id));
  const light = (id, delay) => nodes.set(id, Math.min(nodes.get(id) ?? Infinity, delay));
  const add = (e, delay, reverse = false) => {
    links.set(e.id, { delay, reverse });
    light(reverse ? e.target : e.source, delay);
    light(reverse ? e.source : e.target, delay + 250);
  };
  const eligible = e => !e.xray_only && e.srcNode?.zone === e.dstNode?.zone && visible(e);
  for (const id of top) if (id.startsWith("fact:")) facts.add(id);
  for (const e of edges) {
    if (e.kind !== "evidence" || !e.source.startsWith("fact:") || !e.target.startsWith("event:")) continue;
    if (!top.has(e.target) || !eligible(e)) continue;
    facts.add(e.source);
    add(e, 100, true);
  }
  const seen = new Map();
  for (const e of edges) {
    const ranked = pathIds.has(e.id) && (e.kind === "has_entity" || e.kind === "fact_link");
    const nearby = facts.has(e.source) && (e.kind === "evidence" || e.kind === "has_entity");
    if ((!ranked && !nearby) || !eligible(e)) continue;
    const key = e.source + "/" + e.kind;
    // Bound decorative highlights, never search results or actual paths.
    if (!ranked && (seen.get(key) || 0) >= 2) continue;
    seen.set(key, (seen.get(key) || 0) + 1);
    if (e.kind === "evidence" && e.target.startsWith("event:")) add(e, 100, true);
    else if (e.kind === "has_entity") add(e, 400);
    else if (ranked) add(e, 620);
  }
  return { links, nodes };
}

// Use the same units as graph timestamps (seconds). A continuous decay avoids
// the harsh visual boundary of a "last N days" filter.
export function activityLift(node, time) {
  if (!Number.isFinite(time) || time <= 0) return 0;
  const last = Number(node.updated_at || node.created_at);
  const created = Number(node.created_at || node.valid_from);
  const at = last <= time ? last : created;
  if (!Number.isFinite(at) || at > time || at <= 0) return 0;
  const recency = Math.exp((at - time) / (14 * 86400));
  return recency * (.5 + .5 * Math.min(1, Math.log2(1 + Math.max(0, Number(node.heat) || 0)) / 4));
}
