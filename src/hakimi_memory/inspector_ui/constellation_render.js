// Rendering uses all edge kinds, including projections that deliberately do
// not belong to the graph's retrieval/physics adjacency. Keep painter order.
const NO_EDGES = [];

// A pan changes label bounds on every frame, but rarely their priority.
// Keep the most recent scores in the visible layer. Never cache screen
// coordinates, accepted slots, or the order in which labels are drawn.
export function labelsByPriority(candidates, layers) {
  if (!layers || candidates.length < 128) {
    return candidates.slice().sort((a, b) => b.placeScore - a.placeScore);
  }
  let dirty = !layers.labelOrder;
  for (const item of candidates) {
    const star = item.star;
    if (star.score !== item.placeScore) {
      star.score = item.placeScore;
      dirty = true;
    }
    star.candidate = item;
  }
  if (dirty) {
    layers.labelOrder ??= layers.stars.slice();
    layers.labelOrder.sort((a, b) => b.score - a.score || a.index - b.index);
  }
  const ordered = [];
  for (const star of layers.labelOrder) {
    if (!star.candidate) continue;
    ordered.push(star.candidate);
    star.candidate = null;
  }
  return ordered;
}

export class GalaxyEdgeIndex {
  constructor(edges) {
    this.edges = edges;
    this.incident = new Map();
    this.duplicates = [];
    this.last = null;
    const add = (id, edge) => {
      const list = this.incident.get(id);
      if (list) list.push(edge);
      else this.incident.set(id, [edge]);
    };
    for (const edge of edges) {
      add(edge.source, edge);
      if (edge.source !== edge.target) add(edge.target, edge);
      if (edge.kind === "duplicate") this.duplicates.push(edge);
    }
  }

  // Only narrow the candidates. Time, layer, core-ray budgets and the final
  // visibility rules are still evaluated at draw time.
  candidates(graph, focusId, illumination) {
    const { selectedId, hoveredEdge, searchHits, searchPathEdges } = graph;
    const xray = graph.xrayMode || graph.onlyIssues;
    const hasSearch = searchHits.size > 0 || searchPathEdges.size > 0;
    if (!hasSearch && !hoveredEdge && (!selectedId || selectedId === focusId)) {
      if (!focusId) return xray ? this.duplicates : NO_EDGES;
      if (!xray || !this.duplicates.length) return this.incident.get(focusId) || NO_EDGES;
    }

    // A search bridge may have neither endpoint in the result set. Filter
    // once per combination, preserving parallel edges and their original order.
    const version = graph._searchVersion;
    const last = this.last;
    if (last && last.focusId === focusId && last.selectedId === selectedId &&
        last.hoveredEdge === hoveredEdge && last.xray === xray &&
        last.version === version && last.illumination === illumination) {
      return last.edges;
    }
    const active = id => id === focusId || id === selectedId || searchHits.has(id);
    const edges = this.edges.filter(e =>
      active(e.source) || active(e.target) || e.id === hoveredEdge?.id ||
      (xray && e.kind === "duplicate") || searchPathEdges.has(e.id) || illumination?.links.has(e.id)
    );
    this.last = { focusId, selectedId, hoveredEdge, xray, version, illumination, edges };
    return edges;
  }
}

// Record the pixels actually drawn on the transparent canvas. Erase them at
// the start of the next frame, even when the camera or the set of effects has
// changed. Never clip Canvas drawing or redraw any part of the opaque base.
export class OverlayDamage {
  constructor() {
    this.left = this.top = this.right = this.bottom = 0;
  }

  begin(ctx, width, height, cam, dpr) {
    // One clear call even for many moving particles. For widespread effects
    // allow a full clear, so the browser can discard the previous buffer.
    const w = this.right - this.left;
    const h = this.bottom - this.top;
    if (w > 0 && h > 0) {
      if (w * h > width * height / 2) ctx.clearRect(0, 0, width, height);
      else ctx.clearRect(this.left, this.top, w, h);
    }
    this.left = this.width = width;
    this.top = this.height = height;
    this.right = this.bottom = 0;
    this.dpr = dpr;
    this.x = cam.x * dpr;
    this.y = cam.y * dpr;
    this.scale = cam.scale * dpr;
  }

  circle(x, y, r) {
    this.cover(x - r, y - r, x + r, y + r);
  }

  cover(left, top, right, bottom) {
    // Outward rounding plus two physical pixels for antialiasing. Skip
    // offscreen marks before forming the union, especially after a zoom.
    const l = Math.max(0, Math.floor(this.x + left * this.scale) - 2);
    const t = Math.max(0, Math.floor(this.y + top * this.scale) - 2);
    const r = Math.min(this.width, Math.ceil(this.x + right * this.scale) + 2);
    const b = Math.min(this.height, Math.ceil(this.y + bottom * this.scale) + 2);
    if (l < r && t < b) {
      this.left = Math.min(this.left, l);
      this.top = Math.min(this.top, t);
      this.right = Math.max(this.right, r);
      this.bottom = Math.max(this.bottom, b);
    }
  }

  present(canvas) {
    if (!canvas?.style || this.left >= this.right || this.top >= this.bottom) return;
    // A small clearRect can still cause a full-screen layer to be composited
    // behind the glass HUD. Limit the layer *after* drawing, with spare room
    // so a pulsing ring or moving bead doesn't change the style every frame.
    const { left, top, right, bottom, width, height, clip } = this;
    const dx = width / 16, dy = height / 16;
    if (clip && left >= clip.l && top >= clip.t && right <= clip.r && bottom <= clip.b &&
        clip.r - clip.l <= right - left + 4 * dx && clip.b - clip.t <= bottom - top + 4 * dy) return;

    const l = Math.max(0, left - dx), t = Math.max(0, top - dy);
    const r = Math.min(width, right + dx), b = Math.min(height, bottom + dy);
    this.clip = { l, t, r, b };
    // Whole CSS pixels avoid fractional compositor sampling. Leave an extra
    // backing pixel for rounding of canvas.width/height at fractional DPR.
    const inset = v => Math.max(0, Math.floor((v - 1) / this.dpr));
    canvas.style.clipPath = `inset(${inset(t)}px ${inset(width - r)}px ${inset(height - b)}px ${inset(l)}px)`;
  }
}
