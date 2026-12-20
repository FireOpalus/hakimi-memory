/**
 * A second projection of the same stars. Only real graph edges participate in
 * traversal. Groups and labels live for this authenticated page session only.
 */
import { seedFocusedTopicSolarSystem } from "./galaxy_layout.js";

const TINTS = [173, 215, 268, 33, 343, 194, 138, 232, 12, 295];
const SELF_TINTS = [296, 314, 280, 330, 268, 304, 340, 288, 274, 322];
const OTHER = "other";
const SESSIONS = "sessions";
const SELF = "self";
const WORLD = "world";
const generic = new Set(["owner", "用户", "项目", "配置", "偏好", "决策", "开发", "系统", "me", "event"]);
const order = (a, b) => a < b ? -1 : a > b ? 1 : 0;

function normalizeSelfClusterId(raw) {
  if (typeof raw !== "string") return "";
  const trimmed = raw.trim();
  if (!trimmed) return "";
  if (trimmed.startsWith("self:") && trimmed.length > 5) return trimmed.slice(5);
  if (trimmed.startsWith("self_") && trimmed.length > 5) return trimmed.slice(5);
  return trimmed;
}

function isSelfSemanticTopicGroup(g) {
  return Boolean(
    g &&
      (g.isSelfSemanticGroup ||
        String(g.key || "").startsWith("self:") ||
        g.neb?.isSelfNebula)
  );
}

function termList(fact) {
  const terms = new Map();
  for (const word of [...(fact.entities || []), ...(fact.tags || [])]) {
    const name = String(word).normalize("NFKC").trim().replace(/^[@#]/, "");
    const key = name.toLowerCase();
    // Avoid free-text excerpts, paths, opaque identifiers or credential-shaped labels.
    if (!/^[\p{L}][\p{L}\d. _+-]{1,19}$/u.test(name) || /\d{6}/.test(name) || generic.has(key)) continue;
    if (!terms.has(key)) terms.set(key, name);
  }
  return terms;
}

// Name from the distinguishing entities and tags of facts valid at this
// instant. No archived dialogue, hidden future title or generated copy.
export function nameTopics(groups, eligible) {
  const global = new Map();
  const tables = new Map();
  let total = 0;
  for (const g of groups) {
    const table = new Map();
    tables.set(g, table);
    if (isSelfSemanticTopicGroup(g)) continue;
    for (const fact of g.facts) {
      if (!eligible(fact)) continue;
      total++;
      for (const [key, name] of termList(fact)) {
        if (!table.has(key)) table.set(key, { key, name, count: 0 });
        table.get(key).count++;
        global.set(key, (global.get(key) || 0) + 1);
      }
    }
  }
  const same = new Map();
  for (const g of groups) {
    if (isSelfSemanticTopicGroup(g)) {
      const rawLabel = typeof g.selfClusterLabel === "string" ? g.selfClusterLabel.trim() : "";
      const nebLabel = typeof g.neb?.name === "string" ? g.neb.name.trim() : "";
      g.name = rawLabel || nebLabel || "自身记忆";
      const srcTerms = Array.isArray(g.selfClusterTerms)
        ? g.selfClusterTerms
        : Array.isArray(g.neb?.terms)
          ? g.neb.terms
          : [];
      g.terms = srcTerms.slice(0, 4);
      g.highlights = new Set();
      continue;
    }
    if (g.key === SESSIONS || g.key === OTHER || g.key === SELF || g.key === WORLD) {
      if (g.key === SELF) {
        g.name = "自身记忆";
      } else if (g.key === WORLD) {
        g.name = "公共经历";
      } else if (g.key === OTHER) {
        g.name = "未归类";
      } else {
        const members = (g.primary || []).filter((n) => eligible(n));
        const pool = members.length ? members : g.primary || [];
        let hasPrivate = false;
        let hasGroup = false;
        let hasTyped = false;
        for (const n of pool) {
          const sk = String(n?.session_kind || "").toLowerCase();
          const rawLabel = String(n?.label || n?.raw_id || "");
          if (sk) hasTyped = true;
          if (sk === "private" || /私聊|\bprivate\b/i.test(rawLabel)) {
            hasPrivate = true;
          } else if (sk === "group" || /群|\bgroup\b/i.test(rawLabel)) {
            hasGroup = true;
          }
        }
        if (hasPrivate && hasGroup) g.name = "会话记忆";
        else if (hasPrivate) g.name = "私聊会话";
        else if (hasTyped && !hasGroup) g.name = "会话记忆";
        else g.name = "群聊会话";
      }
      g.terms = [];
      g.highlights = new Set();
      continue;
    }
    const terms = [...tables.get(g).values()];
    // Favor coverage within this topic, discounted by document frequency.
    const score = t => t.count * Math.log(1 + total / global.get(t.key));
    terms.sort((a, b) => score(b) - score(a) || order(a.key, b.key));
    g.terms = terms.slice(0, 4).map(t => t.name);
    g.highlights = new Set(terms.filter(t => t.count >= 2).map(t => t.key));
    g.name = g.terms[0] || "话题 " + (g.slot + 1);
    const key = g.name.toLowerCase();
    if (!same.has(key)) same.set(key, []);
    same.get(key).push(g);
  }
  for (const [baseKey, siblings] of same.entries()) {
    if (siblings.length < 2) continue;
    const candLists = siblings.map((g) => {
      const seen = new Set([baseKey]);
      const cands = [];
      for (const raw of (g.terms || []).slice(1)) {
        const name = String(raw || "").trim();
        const key = name.toLowerCase();
        if (!key || seen.has(key)) continue;
        seen.add(key);
        cands.push({ key, name });
      }
      return cands;
    });
    const candFreq = new Map();
    for (const cands of candLists) {
      for (const c of cands) candFreq.set(c.key, (candFreq.get(c.key) || 0) + 1);
    }
    const chosen = new Array(siblings.length).fill(null);
    const used = new Set();
    // Pass 1: prefer top secondary term unique within this collision group
    for (let i = 0; i < siblings.length; i += 1) {
      const pick = candLists[i].find((c) => candFreq.get(c.key) === 1 && !used.has(c.key));
      if (pick) {
        chosen[i] = pick;
        used.add(pick.key);
      }
    }
    // Pass 2: assign remaining siblings only when the secondary term truly distinguishes them
    const remaining = [];
    for (let i = 0; i < siblings.length; i += 1) {
      if (!chosen[i]) remaining.push(i);
    }
    for (const idx of remaining) {
      const pick = candLists[idx].find((c) => {
        if (used.has(c.key)) return false;
        if (remaining.length === 1) return true;
        return !remaining.some(
          (other) =>
            other !== idx &&
            !chosen[other] &&
            candLists[other].some((oc) => oc.key === c.key) &&
            candLists[other].every((oc) => used.has(oc.key) || oc.key === c.key)
        );
      });
      if (pick) {
        chosen[idx] = pick;
        used.add(pick.key);
      }
    }
    const fallback = [];
    for (let i = 0; i < siblings.length; i += 1) {
      if (chosen[i]) {
        siblings[i].name = `${siblings[i].name} · ${chosen[i].name}`;
      } else {
        fallback.push(siblings[i]);
      }
    }
    if (fallback.length >= 2) {
      fallback.forEach((g, i) => { g.name += " " + (i + 1); });
    }
  }
  const finalSame = new Map();
  for (const g of groups) {
    if (
      g.key === SESSIONS ||
      g.key === OTHER ||
      g.key === SELF ||
      g.key === WORLD ||
      isSelfSemanticTopicGroup(g)
    ) {
      continue;
    }
    const key = String(g.name || "").toLowerCase();
    if (!key) continue;
    if (!finalSame.has(key)) finalSame.set(key, []);
    finalSame.get(key).push(g);
  }
  for (const siblings of finalSame.values()) {
    if (siblings.length < 2) continue;
    siblings.forEach((g, i) => { g.name += " " + (i + 1); });
  }
}

// Cluster numbers may be permuted by fitting. Match on shared fact IDs, never
// a displayed name. A tiny overlap can't take over a large unrelated group.
function matchGroups(fresh, previous) {
  const candidates = [];
  for (const g of fresh) {
    for (const old of previous?.groups || []) {
      if (!Number.isInteger(old.slot) || !old.facts.length) continue;
      const shared = g.facts.reduce((n, fact) => n + Number(old.members.has(fact.id)), 0);
      const overlap = shared / (g.facts.length + old.facts.length - shared);
      if (overlap >= 0.20) candidates.push({ g, old, overlap });
    }
  }
  const taken = new Set();
  candidates.sort((a, b) => b.overlap - a.overlap);
  for (const { g, old } of candidates) {
    if (g.key || taken.has(old.slot)) continue;
    g.key = old.key;
    g.slot = old.slot;
    g.place = old.place;
    taken.add(g.slot);
  }
  let serial = previous?.serial || 0;
  let slot = 0;
  for (const g of fresh) {
    if (!g.key) {
      while (taken.has(slot)) slot++;
      g.slot = slot++;
      g.key = "t" + serial++;
    }
    g.hue = TINTS[g.slot % TINTS.length];
  }
  return serial;
}

export function indexTopics(data, nodes, previous = null) {
  if (data?.version !== 1 || !Number.isInteger(data.group_count) ||
      data.group_count < 1 || data.group_count > 128 || !data.by_node) return null;
  const group = (key, hue) => ({ key, hue, primary: [], members: new Set(), facts: [] });
  const main = Array.from({ length: data.group_count }, (_, sourceIndex) => ({ ...group(null), sourceIndex }));
  const other = group(OTHER, 210);
  const selfGroup = group(SELF, 286);
  const worldGroup = group(WORLD, 162);
  const sessions = group(SESSIONS, 255);
  const selfSemanticMap = new Map();
  const selfSemanticTermSets = new Map();
  const ensureSelfSemanticGroup = (cid) => {
    const key = `self:${cid}`;
    let sg = selfSemanticMap.get(key);
    if (!sg) {
      sg = {
        ...group(key, SELF_TINTS[0]),
        isSelfSemanticGroup: true,
        selfClusterLabel: "",
        selfClusterTerms: [],
      };
      selfSemanticMap.set(key, sg);
      selfSemanticTermSets.set(key, new Set());
    }
    return sg;
  };
  const byNode = new Map();
  for (const n of nodes) {
    const assignment = data.by_node[n.id];
    let list = [];
    if (n.kind === "self_fact" || n.zone === "self") {
      const m = n.meta || {};
      const primaryId = m.primary_topic_id;
      const secondaryId = m.secondary_topic_id;
      if (m.homing_mode === "homed" && Number.isInteger(primaryId) && main[primaryId]) {
        list = [main[primaryId]];
        if (Number.isInteger(secondaryId) && secondaryId !== primaryId && main[secondaryId]) {
          list.push(main[secondaryId]);
        }
      } else {
        const rawCid = typeof m.self_cluster_id === "string" ? m.self_cluster_id.trim() : "";
        const cid = normalizeSelfClusterId(rawCid);
        if (cid && cid !== "general") {
          const sg = ensureSelfSemanticGroup(cid);
          const rawLabel =
            typeof m.self_cluster_label === "string" ? m.self_cluster_label.trim() : "";
          if (
            rawLabel &&
            (!sg.selfClusterLabel ||
              sg.selfClusterLabel === "哈基米自身记忆" ||
              sg.selfClusterLabel === "自身记忆")
          ) {
            sg.selfClusterLabel = rawLabel;
          }
          if (Array.isArray(m.self_cluster_terms)) {
            const seen = selfSemanticTermSets.get(sg.key);
            for (const rawTerm of m.self_cluster_terms) {
              if (typeof rawTerm !== "string") continue;
              const t = rawTerm.trim();
              if (!t) continue;
              const tk = t.toLowerCase();
              if (!seen.has(tk)) {
                seen.add(tk);
                sg.selfClusterTerms.push(t);
              }
            }
          }
          list = [sg];
        } else {
          list = [selfGroup];
        }
      }
    } else if (n.kind === "public_experience" || n.zone === 0) {
      list = [worldGroup];
    } else if (n.kind === "session" || n.zone !== 2) {
      list = [sessions];
    } else if (Array.isArray(assignment)) {
      list = [...new Set(assignment.filter(i => Number.isInteger(i) && main[i]).map(i => main[i]))];
    }
    if (!list.length) list.push(other);
    const [home] = list;
    home.primary.push(n);
    if (n.kind === "fact") home.facts.push(n);
    for (const g of list) g.members.add(n.id);
    byNode.set(n.id, list);
  }
  const selfSemanticGroups = [...selfSemanticMap.values()]
    .filter(g => g.primary.length)
    .sort((a, b) => b.primary.length - a.primary.length || order(a.key, b.key));
  selfSemanticGroups.forEach((g, idx) => {
    const prev = previous?.byKey?.get(g.key);
    g.hue = Number.isFinite(prev?.hue) ? prev.hue : SELF_TINTS[idx % SELF_TINTS.length];
  });
  const active = main.filter(g => g.primary.length).sort((a, b) => b.primary.length - a.primary.length);
  if (!active.length) return null;
  const serial = matchGroups(active, previous);
  const groups = [...active].sort((a, b) => a.slot - b.slot);
  for (const g of [...selfSemanticGroups, other, selfGroup, sessions, worldGroup]) {
    if (g.primary.length) {
      g.place = previous?.byKey.get(g.key)?.place;
      groups.push(g);
    }
  }
  return { groups, byNode, byKey: new Map(groups.map(g => [g.key, g])), serial, count: active.length };
}

// Place disks in available viewport proportions. Try tangencies around each
// existing disk and keep the most compact non-overlapping arrangement.
export function packTopics(groups, aspect) {
  const ratio = Math.max(0.42, Math.min(3.2, aspect));
  const size = g => Math.max(265, 44 * Math.sqrt(g.primary.length) + 46);
  const stable = groups.every(g => g.place && Math.abs(Math.log(ratio / g.place.aspect)) < 0.20 &&
    Math.abs(size(g) - g.place.r) < 30);
  if (stable) return false;
  const placed = [];
  let x0 = 0, x1 = 0, y0 = 0, y1 = 0;
  for (const g of groups) {
    const r = size(g);
    let best;
    const consider = (x, y) => {
      const w = Math.max(x1, x + r) - Math.min(x0, x - r);
      const h = Math.max(y1, y + r) - Math.min(y0, y - r);
      const cost = Math.max(w / ratio, h) + 0.11 * (w / ratio + h) + 0.085 * Math.hypot(x / ratio, y);
      if (best && best.cost <= cost) return;
      if (placed.some(p => Math.hypot(x - p.x, y - p.y) < r + p.r + 214)) return;
      best = { x, y, r, aspect: ratio, cost };
    };
    consider(0, 0);
    for (const p of placed) {
      for (let i = 0; i < 72; i++) {
        const angle = (i + 2) * Math.PI / 36;
        consider(p.x + Math.cos(angle) * (p.r + r + 215), p.y + Math.sin(angle) * (p.r + r + 215));
      }
    }
    g.place = best;
    placed.push(best);
    x0 = Math.min(x0, best.x - r);
    x1 = Math.max(x1, best.x + r);
    y0 = Math.min(y0, best.y - r);
    y1 = Math.max(y1, best.y + r);
  }
  for (const p of placed) {
    p.x -= (x1 + x0) / 2;
    p.y -= (y1 + y0) / 2;
  }
  return true;
}

export function visibleTopics(index, visible) {
  for (const g of index.groups) g.visible = g.total = 0;
  for (const [id, groups] of index.byNode) {
    if (!visible(id)) continue;
    groups[0].visible++;
    for (const g of groups) g.total++;
  }
}

// Only summarize existing cross-topic evidence when previewing a topic.
// These curves never become hit targets, adjacency entries or stored edges.
export function citationFlows(index, edges, visible) {
  const flows = new Map();
  for (const edge of edges) {
    if (edge.kind !== "evidence" || !visible(edge)) continue;
    const a = index.byNode.get(edge.source)?.[0];
    const b = index.byNode.get(edge.target)?.[0];
    if (!a || !b || a === b) continue;
    for (const [from, to] of [[a, b], [b, a]]) {
      if (!flows.has(from)) flows.set(from, new Map());
      const outgoing = flows.get(from);
      outgoing.set(to, (outgoing.get(to) || 0) + 1);
    }
  }
  return flows;
}

const TAU = 2 * Math.PI;
const empty = new Map();

export class TopicAtlas {
  constructor() {
    this.index = null;
    this.enabled = false;
    this.focus = null;
    this.preview = null;
    this.flows = null;
    this.context = new Set();
    this.trace = null;
    this.saved = new Map();
  }

  get overview() { return this.enabled && !this.focus; }
  get key() { return this.focus?.key || (this.enabled ? "topics" : "orbit"); }

  update(data, nodes, enabled, preserve) {
    this.data = data;
    this.index = indexTopics(data, nodes, preserve ? this.index : null);
    this.enabled = Boolean(enabled && this.index);
    this.focus = this.enabled && preserve && this.index.byKey.get(this.focus?.key) || null;
    this.preview = null;
    this.flows = null;
    this.context.clear();
    this.trace = null;
    for (const key of this.saved.keys()) {
      if (!preserve || (key !== "orbit" && key !== "topics" && !this.index?.byKey.has(key))) {
        this.saved.delete(key);
      }
    }
  }

  change(enabled, key = null) {
    this.enabled = Boolean(enabled && this.index);
    this.focus = this.enabled && this.index.byKey.get(key) || null;
    this.preview = null;
    this.flows = null;
    this.context.clear();
    this.trace = null;
  }

  measure(graph) {
    if (!this.overview) return false;
    const i = graph.viewportInsets;
    const w = Math.max(graph.width - i.left - i.right, 100);
    const h = Math.max(graph.height - i.top - i.bottom, 100);
    return packTopics(this.index.groups, w / h);
  }

  // Use the same conversation-aware placement as the original chart, but in
  // the coordinate system of each group. The force solver cannot join disks.
  place(graph, previous, seed, changed = false) {
    const repacked = this.measure(graph) || changed;
    const groups = this.focus ? [this.focus] : this.index.groups;
    for (const g of groups) {
      const local = (this.focus ? [...g.members].map(id => graph.nodeById.get(id)) : g.primary).filter(Boolean);
      const center = this.focus ? { x: 0, y: 0 } : g.place;
      const lookup = new Map(local.map(n => [n.id, n]));
      const r = this.focus
        ? seedFocusedTopicSolarSystem(local, graph.adjacency, lookup)
        : seed(local, empty, graph.adjacency, lookup);
      if (this.focus) {
        this.radius = Number.isFinite(r) && r > 0 ? r : Math.max(180, 44 * Math.sqrt(local.length));
      }
      for (const n of local) {
        if (!Number.isFinite(n.homeX)) n.homeX = n.x || 0;
        if (!Number.isFinite(n.homeY)) n.homeY = n.y || 0;
        n.homeX += center.x;
        n.homeY += center.y;
        n.anchorStrength = this.focus
          ? (Number.isFinite(n.anchorStrength) && n.anchorStrength > 0 ? n.anchorStrength : (n.orbit === 0 ? 0.55 : 0.14))
          : (n.orbit === 0 ? 0.55 : 0.16);
        n.radialStrength = 0;
        const old = previous.get(n.id);
        n.topicHome = g.key;
        if (old && old.topicHome === g.key && (!repacked || old.pinnedPos)) {
          n.x = old.x;
          n.y = old.y;
          n.homeX = old.homeX;
          n.homeY = old.homeY;
        } else {
          n.x = n.homeX;
          n.y = n.homeY;
        }
      }
    }
  }

  // A focused topic still shows an inspected node's actual neighbors and
  // complete reader selection. No virtual edges and no duplicate copies.
  reveal(graph) {
    this.context.clear();
    this.trace = null;
    if (!this.enabled || !graph.selectedId) return;
    const selected = graph.nodeById.get(graph.selectedId);
    const key = selected?.kind === "event" && selected.meta?.conversation_key;
    if (key && graph.visibleKinds.has("conversation")) {
      this.trace = new Set(["conversation:" + key]);
      for (const n of graph.nodes) {
        if (n.kind === "event" && n.meta?.conversation_key === key) this.trace.add(n.id);
      }
    }
    if (!this.focus) return;
    const add = id => {
      const n = graph.nodeById.get(id);
      if (n && !this.focus.members.has(id) && graph.getNodeTemporalState(n).visible) {
        this.context.add(id);
      }
    };
    add(graph.selectedId);
    for (const id of graph.adjacency.get(graph.selectedId) || []) add(id);
    for (const id of this.trace || []) add(id);
    for (const id of graph.episodeFocus?.nodes || []) add(id);
    for (const id of graph.adjacency.get(graph.episodeFocus?.current) || []) add(id);
    let i = 0;
    for (const id of this.context) {
      const n = graph.nodeById.get(id);
      const angle = TAU * i++ / this.context.size;
      const r = this.radius + 130;
      n.topicHome = "context";
      n.vx = n.vy = n.radialStrength = 0;
      n.anchorStrength = 0.22;
      n.orbit = r;
      n.x = n.homeX = Math.cos(angle) * r;
      n.y = n.homeY = Math.sin(angle) * r;
    }
  }

  contains(id) {
    return !this.focus || this.focus.members.has(id) || this.context.has(id);
  }

  refresh(graph) {
    if (!this.enabled) return;
    const index = this.index;
    nameTopics(index.groups, n => graph.getNodeTemporalState(n).activeAtTime);
    visibleTopics(index, id => {
      const n = graph.nodeById.get(id);
      return graph.inBaseLayer(n) && graph.getNodeTemporalState(n).visible;
    });
    this.flows = this.overview ? citationFlows(index, graph.edges, e => graph.isEdgeVisible(e)) : null;
  }

  draw(ctx, graph, dark) {
    const { cam, selectedId, searchHits, hoveredId } = graph;
    const quiet = Boolean(selectedId || searchHits.size || hoveredId || graph.xrayMode);
    const preview = !quiet && this.preview;
    const current = this.index.byNode.get(hoveredId || selectedId)?.[0];
    const project = g => graph.worldToScreen(g.place.x, g.place.y);
    const links = this.flows?.get(preview);
    ctx.save();
    if (links) {
      const a = project(preview);
      for (const [g, weight] of links) {
        const b = project(g);
        const distance = Math.hypot(a.x - b.x, a.y - b.y) || 1;
        const x = (b.x - a.x) / distance, y = (b.y - a.y) / distance;
        const start = preview.place.r * cam.scale, end = g.place.r * cam.scale;
        ctx.lineWidth = Math.min(3.5, 0.6 + Math.log1p(weight) * 0.85);
        ctx.strokeStyle = "hsla(" + preview.hue + ", 76%, " + (dark ? "70%" : "35%") + ", .63)";
        ctx.beginPath();
        ctx.moveTo(a.x + start * x, a.y + start * y);
        ctx.lineTo(b.x - end * x, b.y - end * y);
        ctx.stroke();
      }
    }
    for (const g of this.index.groups) {
      const { x, y } = project(g);
      const r = g.place.r * cam.scale;
      const highlight = preview === g || g === current;
      if (!g.visible || x + r < -80 || y + r < -80 || x - r > graph.width + 80 || y - r > graph.height + 80) continue;
      const colour = (a, light = dark ? 65 : 38) => "hsla(" + g.hue + ",75%," + light + "%," + a + ")";
      ctx.globalAlpha = highlight ? 1 : quiet || (preview && !links?.has(g)) ? 0.38 : 0.9;
      const gradient = ctx.createRadialGradient(x, y, 0, x, y, 1.32 * r);
      gradient.addColorStop(0, colour(highlight ? 0.28 : 0.18));
      gradient.addColorStop(0.48, colour(0.11));
      gradient.addColorStop(0.76, colour(0.03));
      gradient.addColorStop(1, colour(0));
      ctx.fillStyle = gradient;
      ctx.fillRect(x - 1.32 * r, y - 1.32 * r, 2.64 * r, 2.64 * r);
      ctx.strokeStyle = colour(highlight ? 0.72 : 0.26);
      ctx.lineWidth = highlight ? 1.35 : 0.85;
      ctx.beginPath();
      ctx.arc(x, y, r, 0, TAU);
      ctx.stroke();
      ctx.beginPath();
      const offset = (g.slot || 0) * 1.38 - 0.7;
      ctx.arc(x, y, r + 3.5, offset, offset + 0.76);
      ctx.strokeStyle = colour(highlight ? 0.96 : 0.55);
      ctx.lineWidth = 1.35;
      ctx.stroke();
    }
    ctx.restore();
    graph.callbacks.onTopicFrame?.(quiet, cam);
  }
}
