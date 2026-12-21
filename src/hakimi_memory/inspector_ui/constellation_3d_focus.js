import { STAR_TYPES, starKind } from "./star_types.js";

const sat = x => Math.max(0, Math.min(1, x));
const ease = x => x * x * (3 - 2 * x);

// Allocate more strands to a selected black hole than to a regular node.
// Use the actual open sky, excluding the inspector and the HUD.
export function streamLimit(core, selected, bounds) {
  if (!selected) return core ? 8 : 4;
  const width = Math.max(0, bounds.right - bounds.left);
  const height = Math.max(0, bounds.bottom - bounds.top);
  if (!core) return Math.min(12, Math.max(5, Math.floor(width / 63)));
  return Math.min(60, Math.max(12, Math.round(Math.sqrt(width * height) / 14)));
}

function coreStrength(link, index) {
  if (link.search) return 0.76;
  if (link.edge.kind === "core_affinity") return link.edge.meta?.salience === "primary" ? 0.19 : 0.13;
  return 0.23 + 0.25 * Math.exp(-index / 7);
}

// Choose distinct directions *after* projection. Real relations rank ahead
// of synthetic affinities. Keep the full set in the graph and inspector.
export function chooseStreams(links, origin, projected, bounds, limit) {
  if (!origin?.visible || !limit) return [];
  const { left, right, top, bottom } = bounds;
  const candidates = [];
  for (const link of links) {
    const p = projected.get(link.peer);
    if (!p?.visible || p.sx < left || p.sx > right || p.sy < top || p.sy > bottom) continue;
    const dx = p.sx - origin.sx, dy = p.sy - origin.sy;
    const len = Math.hypot(dx, dy);
    if (links.length > limit) {
      if (len < origin.radiusPx + p.radiusPx + 10) continue;
    } else if (!streamCurve(origin, p, 1, link.seed)) continue;
    const direct = link.edge.kind !== "core_affinity";
    const primary = link.edge.meta?.salience === "primary" || p.node.pinned;
    const score = (link.search ? 20 : direct ? 4 : primary ? 2 : 0)
      + Math.min(1, (p.node.heat || 0) / 10) + Math.min(1, len / 170);
    candidates.push({ link, p, ux: dx / len, uy: dy / len, score });
  }
  candidates.sort((a, b) => b.score - a.score || a.link.seed - b.link.seed);
  const kept = [];
  function fill(count, cosine, gap) {
    for (const item of candidates) {
      if (kept.length >= count) break;
      if (kept.some(k => k.link.peer === item.link.peer ||
          (links.length > limit && (k.ux * item.ux + k.uy * item.uy > cosine ||
          Math.hypot(k.p.sx - item.p.sx, k.p.sy - item.p.sy) < gap)))) continue;
      kept.push(item);
    }
  }
  // First distribute the brighter paths, then fill in the finer structure.
  if (origin.isCore && limit > 10) {
    fill(8, 0.966, 18);
    fill(limit, Math.cos(1.9 / limit), 7);
  } else fill(limit, 0.975, 16);
  return kept.map(k => k.link);
}

// Bend in the image plane so the accretion curl is readable even edge-on.
// Both ends are reprojected from live world coordinates on every frame.
export function streamCurve(from, to, spin, seed) {
  const dx = to.sx - from.sx, dy = to.sy - from.sy;
  const distance = Math.hypot(dx, dy);
  const gap = from.isCore ? from.radiusPx * 1.13 : Math.max(3, from.radiusPx * 0.62);
  const end = to.isCore ? to.radiusPx * 1.13 : Math.max(2, to.radiusPx * 0.38);
  if (distance <= gap + end + 1) return null;
  const bend = Math.min(116, distance * (from.isCore ? 0.37 : 0.17)) * (0.83 + 0.34 * seed) * spin;
  const cx = from.sx + dx * 0.36 - dy / distance * bend;
  const cy = from.sy + dy * 0.36 + dx / distance * bend;
  const startT = gap / Math.hypot(cx - from.sx, cy - from.sy);
  const endT = end / Math.hypot(cx - to.sx, cy - to.sy);
  return {
    x: from.sx + (cx - from.sx) * startT, y: from.sy + (cy - from.sy) * startT,
    cx, cy,
    ex: to.sx + (cx - to.sx) * endT, ey: to.sy + (cy - to.sy) * endT,
  };
}

function at(c, t) {
  const m = 1 - t;
  return {
    x: m * m * c.x + 2 * m * t * c.cx + t * t * c.ex,
    y: m * m * c.y + 2 * m * t * c.cy + t * t * c.ey,
  };
}

function segment(ctx, c, from, to) {
  const a = at(c, from), b = at(c, to);
  const k = to - from, m = 1 - from;
  ctx.beginPath();
  ctx.moveTo(a.x, a.y);
  ctx.quadraticCurveTo(
    a.x + k * (m * (c.cx - c.x) + from * (c.ex - c.cx)),
    a.y + k * (m * (c.cy - c.y) + from * (c.ey - c.cy)),
    b.x, b.y
  );
}

function spark(ctx, p, r, color, opacity) {
  ctx.fillStyle = color;
  ctx.globalAlpha = opacity * 0.16;
  ctx.beginPath();
  ctx.arc(p.x, p.y, r * 2.5, 0, Math.PI * 2);
  ctx.fill();
  ctx.globalAlpha = opacity;
  ctx.beginPath();
  ctx.arc(p.x, p.y, r, 0, Math.PI * 2);
  ctx.fill();
}

function paintStream(ctx, curve, color, endColor, age, strength, dark, interactive, projectedEdges) {
  // Conversation/thread links must remain clickable from the first frame.
  const reveal = interactive ? 1 : ease(sat(age / 0.56));
  if (!reveal) return;
  const tip = at(curve, reveal);
  const grad = ctx.createLinearGradient(curve.x, curve.y, curve.ex, curve.ey);
  grad.addColorStop(0, color);
  grad.addColorStop(0.55, color + "af");
  grad.addColorStop(1, endColor + "88");
  segment(ctx, curve, 0, reveal);
  ctx.strokeStyle = grad;
  if (dark) {
    ctx.lineWidth = 3.2;
    ctx.globalAlpha = strength * 0.13;
    ctx.stroke();
  }
  ctx.lineWidth = 0.73 + strength * 0.5;
  ctx.globalAlpha = strength;
  ctx.stroke();
  if (interactive) {
    let a = curve;
    for (let i = 1; i <= 12; i++) {
      const b = at(curve, reveal * i / 12);
      projectedEdges.push({ ...interactive, x0: a.x, y0: a.y, x1: b.x, y1: b.y });
      a = b;
    }
  }
  // One wave travels out, then the light slips back towards the horizon.
  // Finish on a clean static filament before the renderer returns to sleep.
  const u = sat((age - 0.56) / 0.82);
  if (reveal < 1) {
    spark(ctx, tip, 1.55, color, strength * Math.sin(Math.PI * reveal));
  } else if (u > 0 && u < 1) {
    const head = 1 - u;
    const tail = Math.min(1, head + 0.16);
    const a = at(curve, head), b = at(curve, tail);
    const pulse = Math.sin(Math.PI * u) * strength;
    const light = dark ? "#fff5e7" : color;
    const streak = ctx.createLinearGradient(a.x, a.y, b.x, b.y);
    streak.addColorStop(0, light);
    streak.addColorStop(1, color + "00");
    segment(ctx, curve, head, tail);
    ctx.globalAlpha = pulse;
    ctx.lineWidth = 1.6;
    ctx.strokeStyle = streak;
    ctx.stroke();
    spark(ctx, a, 1.5, light, pulse);
  }
  spark(ctx, { x: curve.ex, y: curve.ey }, 1.4, endColor, strength * reveal);
}

function isGoldCore(node, graph) {
  return node.id === graph.galaxyState?.core?.boiserNode?.id || node.kind === "core_boiser";
}

function streamColor(link, from, graph, theme) {
  const dark = theme === "dark";
  if (link.search) return dark ? "#48ceff" : "#0369a1";
  if (link.edge.kind === "supersedes") return dark ? "#fa7085" : "#bf1c42";
  if (link.edge.kind === "projection" || link.edge.meta?.projected_conversation) return dark ? "#5eebd4" : "#0f756e";
  if (!from.isCore) return STAR_TYPES[starKind(from.node, graph.domainView)][theme];
  if (isGoldCore(from.node, graph)) return dark ? "#ffb764" : "#b35915";
  return dark ? "#d799ff" : "#8b3dc0";
}

export class FocusStreams {
  id = null;
  links = [];
  highlights = [];
  basePaths = [];
  paths = [];
  started = 0;
  drawn = 0;

  set(id, selected, links, now, scene, highlights = []) {
    this.highlights = highlights;
    if (!scene) this.outgoing = null;
    if (id !== this.id || selected !== this.selected) {
      // Retract a settled selection once. Never leave a trail of transient
      // hover paths or retain the entire previous graph.
      this.outgoing = scene && this.selected && id !== this.id && now - this.started >= 0.9
        ? { id: this.id, paths: this.paths, start: now, pointer: this.pointer } : null;
      this.started = now;
      this.basePaths = [];
      this.paths = [];
      this.refresh = true;
    }
    if (scene !== this.scene) this.refresh = true;
    this.scene = scene;
    this.id = id;
    this.selected = selected;
    this.links = links;
  }

  draw(ctx, projected, edges, bounds, view) {
    this.drawn = 0;
    const steady = view.graph.reducedMotion || view.graph.physicsPaused;
    if (steady || (this.outgoing && view._effectSec - this.outgoing.start >= 0.22)) this.outgoing = null;
    const origin = projected.get(this.id);
    if (!origin?.visible || !this.links.length) {
      this.paths = [];
      this.basePaths = [];
      this.refresh = true;
      if (!this.outgoing && !this.highlights.length) return;
    }
    ctx.save();
    ctx.lineCap = "round";
    // The overlay sits above both WebGL horizons. Cut each out separately
    // to avoid a bright line through the other hole when the orbits overlap.
    for (const node of view._visibleCoreNodes) {
      const hole = projected.get(node.id);
      if (!hole?.visible || !ctx.clip) continue;
      ctx.beginPath();
      ctx.rect(0, 0, view.width, view.height);
      ctx.moveTo(hole.sx + hole.radiusPx, hole.sy);
      ctx.arc(hole.sx, hole.sy, hole.radiusPx, 0, Math.PI * 2);
      ctx.clip("evenodd");
    }
    // Search paths and hovered links can touch a moving horizon even
    // without a selected node. Keep their hit segments in the same frame.
    for (const { edge, srcId, dstId, color, interactive } of this.highlights) {
      const a = projected.get(srcId), b = projected.get(dstId);
      if (!a || !b || (!a.visible && !b.visible)) continue;
      ctx.beginPath();
      ctx.moveTo(a.sx, a.sy);
      ctx.lineTo(b.sx, b.sy);
      ctx.strokeStyle = color;
      ctx.lineWidth = 1;
      ctx.stroke();
      if (interactive) edges.push({
        edge, x0: a.sx, y0: a.sy, x1: b.sx, y1: b.sy,
        depth: (a.depth + b.depth) * 0.5, interactive: true,
      });
    }
    if (this.outgoing) this._retract(ctx, projected, view);
    if (steady) this.started = view._effectSec - 2;
    if (origin?.visible && this.links.length) this._drawCurrent(ctx, origin, projected, edges, bounds, view);
    ctx.restore();
  }

  _retract(ctx, projected, view) {
    const { id, paths, start, pointer } = this.outgoing;
    const from = projected.get(id);
    if (!from?.visible || !from.isCore) return;
    const spin = isGoldCore(from.node, view.graph) ? 1 : -1;
    const remaining = 1 - ease(sat((view._effectSec - start) / 0.22));
    for (const [i, link] of paths.entries()) {
      const to = projected.get(link.peer);
      if (!to?.visible) continue;
      const curve = streamCurve(from, to, spin, link.seed);
      if (!curve) continue;
      segment(ctx, curve, 0, remaining);
      ctx.strokeStyle = streamColor(link, from, view.graph, view._theme);
      ctx.globalAlpha = remaining * (pointer && pointer !== link.peer ? 0.045 : coreStrength(link, i) * 0.8);
      ctx.lineWidth = 0.86;
      ctx.stroke();
    }
  }

  _drawCurrent(ctx, origin, projected, edges, bounds, view) {
    const graph = view.graph;
    const pointer = view._neighborId || (view._hoveredId !== this.id && view._hoveredId) || null;
    const dark = view._theme === "dark";
    const limit = streamLimit(origin.isCore, this.selected, bounds);
    // Hold the same targets as the holes orbit and while the camera moves.
    // Re-evaluate their screen-space separation once the gesture settles.
    const moving = (view._cameraMoving && !view._autoFit) ||
      (view._pointer.moved && view._pointer.down) || view._morphActive;
    if (this.refresh || this.limit !== limit || (this.moving && !moving)) {
      // While the right panel opens, compare with the final viewport. The
      // same targets should finish the wave, even as the center pans.
      const offset = view._screenShift;
      const dx = (offset.x - offset.targetX) * view.width / 2;
      const dy = (offset.targetY - offset.y) * view.height / 2;
      this.basePaths = chooseStreams(this.links, origin, projected, {
        left: bounds.left + dx, right: bounds.right + dx,
        top: bounds.top + dy, bottom: bounds.bottom + dy,
      }, limit);
      this.limit = limit;
      this.refresh = false;
      this.pointer = undefined;
    }
    this.moving = moving;
    if (pointer !== this.pointer) {
      this.pointer = pointer;
      this.paths = this.basePaths;
      if (pointer && !this.basePaths.some(link => link.peer === pointer)) {
        const requested = this.links.find(link => link.peer === pointer);
        if (requested) this.paths = [...this.basePaths.slice(0, limit - 1), requested];
      }
    }
    const preview = this.paths.some(path => path.peer === pointer);
    const elapsed = view._effectSec - this.started;
    for (let i = 0; i < this.paths.length; i++) {
      const link = this.paths[i];
      const p = projected.get(link.peer);
      if (!p?.visible) continue;
      const from = p.isCore ? p : origin;
      const to = p.isCore ? origin : p;
      const spin = from.isCore ? (isGoldCore(from.node, graph) ? 1 : -1) : link.seed < 0.5 ? 1 : -1;
      const curve = streamCurve(from, to, spin, link.seed);
      if (!curve) continue;
      this.drawn++;
      const source = streamColor(link, from, graph, view._theme);
      const endColor = STAR_TYPES[starKind(to.node, graph.domainView)][view._theme];
      const active = pointer === link.peer || link.edge === view._hoveredEdge;
      const weight = origin.isCore ? coreStrength(link, i) : link.edge.kind === "core_affinity" ? 0.48 : 0.78;
      const strength = active ? 1 : preview ? weight * 0.21 : weight * (this.selected ? 1 : 0.75);
      // Compress the stagger for a larger set so every pulse resolves before sleep.
      const delay = i * Math.min(0.023, 0.29 / this.paths.length);
      const age = active ? 2 : elapsed - delay - (this.selected ? 0.07 : 0.10);
      const hit = link.interactive ? { edge: link.edge, interactive: true, depth: (from.depth + to.depth) / 2 } : null;
      paintStream(ctx, curve, source, endColor, age, strength, dark, hit, edges);
    }
  }
}
