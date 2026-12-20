/**
 * Hakimi Memory — Spatial Index, Screen Occupancy Grid & Adaptive DPR Engine.
 *
 * Pure ES module with ZERO DOM/window/document dependencies so it runs identically
 * in browsers, Web Workers, and Node.js (`node --test`).
 */

// Safe integer spatial cell key packing for cell coords in [-2^25, 2^25 - 1].
// Covers world/screen coordinates up to +/- 3.2e9 px with zero string allocation
// and zero collisions; falls back to string keys outside that bound.
const CELL_BIAS = 33554432; // 2^25
const CELL_STRIDE = 67108864; // 2^26

function cellKey(cx, cy) {
  if (cx >= -CELL_BIAS && cx < CELL_BIAS && cy >= -CELL_BIAS && cy < CELL_BIAS) {
    return (cx + CELL_BIAS) * CELL_STRIDE + (cy + CELL_BIAS);
  }
  return `${cx},${cy}`;
}

/**
 * Compute adaptive devicePixelRatio capped by both `maxDpr` and a total physical
 * pixel budget (`maxPhysicalPixels`), avoiding excessive backing-store fill rate
 * on 4K/5K displays while keeping crisp 1.8x-2.0x rendering on laptops.
 *
 * @param {number} width
 * @param {number} height
 * @param {number} [rawDevicePixelRatio=1]
 * @param {number} [maxPhysicalPixels=4200000]
 * @param {number} [maxDpr=2]
 * @returns {number}
 */
export function computeAdaptiveDpr(
  width,
  height,
  rawDevicePixelRatio = 1,
  maxPhysicalPixels = 4_200_000,
  maxDpr = 2
) {
  const safeMaxDpr = Number.isFinite(Number(maxDpr)) && Number(maxDpr) >= 1 ? Number(maxDpr) : 2;
  const rawDpr = Math.min(Math.max(1, Number(rawDevicePixelRatio) || 1), safeMaxDpr);
  const area = Math.max(1, (Number(width) || 1) * (Number(height) || 1));
  const safeBudget =
    Number.isFinite(Number(maxPhysicalPixels)) && Number(maxPhysicalPixels) > 0
      ? Number(maxPhysicalPixels)
      : 4_200_000;
  const budgetDpr = Math.sqrt(safeBudget / area);
  return Math.max(1, Math.round(Math.min(rawDpr, budgetDpr) * 100) / 100);
}

/**
 * Uniform world-space spatial hash grid for O(1) star hit-testing with bit-identical
 * reverse-index tie-breaking semantics to the legacy reverse scan.
 */
export class SpatialNodeGrid {
  /**
   * @param {number} [cellSize=96]
   */
  constructor(cellSize = 96) {
    const cs = Number(cellSize);
    this.cellSize = Number.isFinite(cs) && cs > 0 ? cs : 96;
    this.nodes = [];
    this.coreIds = null;
    this.cells = new Map();
    this.coreIndices = [];
    this.maxRadius = 24;
  }

  clear() {
    this.nodes = [];
    this.coreIds = null;
    this.cells = new Map();
    this.coreIndices = [];
    this.maxRadius = 24;
  }

  /**
   * Rebuild the spatial grid from `nodes`. Binary core nodes (`coreIds`) are stored
   * in a dedicated small list because their screen-clamped hit radii grow at low zoom.
   *
   * @param {Array<object>} nodes
   * @param {Set<string>|null} [coreIds=null]
   */
  rebuild(nodes, coreIds = null) {
    const list = Array.isArray(nodes) ? nodes : [];
    const cs = this.cellSize;
    const cells = new Map();
    const coreIndices = [];
    let maxRadius = 24;

    this.nodes = list;
    this.coreIds = coreIds || null;
    this.cells = cells;
    this.coreIndices = coreIndices;

    for (let i = 0; i < list.length; i += 1) {
      const n = list[i];
      if (!n || !Number.isFinite(n.x) || !Number.isFinite(n.y)) continue;
      if (coreIds?.has(n.id)) {
        coreIndices.push(i);
        continue;
      }
      const cx = Math.floor(n.x / cs);
      const cy = Math.floor(n.y / cs);
      const key = cellKey(cx, cy);
      let bucket = cells.get(key);
      if (!bucket) {
        bucket = [];
        cells.set(key, bucket);
      }
      bucket.push(i);
      const r = Number(n.radius) || 12;
      if (r > maxRadius) maxRadius = r;
    }

    this.maxRadius = maxRadius;
  }

  /**
   * Find the closest visible node at world coordinates `(wx, wy)` within its hit radius.
   * On exact distance ties (`d === bestDist`), prefers higher node index `i`, matching
   * `for (let i = nodes.length - 1; i >= 0; i -= 1)` with `d < bestDist` bit-for-bit.
   *
   * @param {number} wx
   * @param {number} wy
   * @param {number} camScale
   * @param {(node: object) => boolean} [isNodeVisibleFn]
   * @param {((node: object) => number)|null} [getCoreBaseRadiusFn=null]
   * @returns {object|null}
   */
  hitTest(wx, wy, camScale, isNodeVisibleFn, getCoreBaseRadiusFn = null) {
    if (!Number.isFinite(wx) || !Number.isFinite(wy) || this.nodes.length === 0) {
      return null;
    }

    const nodes = this.nodes;
    const coreIds = this.coreIds;
    const cs = this.cellSize;
    const safeScale = Math.max(0.05, Number(camScale) || 1);
    const pad = Math.max(6, 8 / safeScale);
    const maxReach = (this.maxRadius || 24) + pad;
    const hasVisFn = typeof isNodeVisibleFn === "function";
    const hasCoreRadiusFn = typeof getCoreBaseRadiusFn === "function";

    let best = null;
    let bestDist = Infinity;
    let bestIdx = -1;

    const testCandidate = (idx) => {
      const n = nodes[idx];
      if (!n) return;
      if (hasVisFn && !isNodeVisibleFn(n)) return;
      const isCore = Boolean(coreIds?.has(n.id));
      const baseR = isCore && hasCoreRadiusFn ? getCoreBaseRadiusFn(n) : (n.radius || 12);
      const hitR = baseR + pad;
      const d = Math.hypot(wx - n.x, wy - n.y);
      if (d <= hitR && (d < bestDist || (d === bestDist && idx > bestIdx))) {
        best = n;
        bestDist = d;
        bestIdx = idx;
      }
    };

    const minCx = Math.floor((wx - maxReach) / cs);
    const maxCx = Math.floor((wx + maxReach) / cs);
    const minCy = Math.floor((wy - maxReach) / cs);
    const maxCy = Math.floor((wy + maxReach) / cs);
    const spanCells = (maxCx - minCx + 1) * (maxCy - minCy + 1);

    if (this.cells.size > 0) {
      if (spanCells <= this.cells.size * 2) {
        for (let cx = minCx; cx <= maxCx; cx += 1) {
          for (let cy = minCy; cy <= maxCy; cy += 1) {
            const bucket = this.cells.get(cellKey(cx, cy));
            if (!bucket) continue;
            for (let k = 0; k < bucket.length; k += 1) {
              testCandidate(bucket[k]);
            }
          }
        }
      } else {
        for (const bucket of this.cells.values()) {
          for (let k = 0; k < bucket.length; k += 1) {
            testCandidate(bucket[k]);
          }
        }
      }
    }

    for (let k = 0; k < this.coreIndices.length; k += 1) {
      testCandidate(this.coreIndices[k]);
    }

    return best;
  }
}

// Screen buckets are typically a few dozen cells from the origin. Keep
// their hot Map keys as small integers, even for negative edge cells.
function screenCellKey(x, y) {
  if (x >= -16384 && x < 16384 && y >= -16384 && y < 16384) {
    return x * 32768 + y;
  }
  return `${x},${y}`;
}

/**
 * Uniform screen-space occupancy grid accelerating label-vs-label AABB collision
 * and label-vs-star-circle coverage checks from O(N^2) to O(1) expected time.
 */
export class ScreenOccupancyGrid {
  /**
   * @param {number} [cellSize=28]
   */
  constructor(cellSize = 28) {
    const cs = Number(cellSize);
    this.cellSize = Number.isFinite(cs) && cs > 0 ? cs : 28;
    this.width = 0;
    this.height = 0;
    this.rectCells = new Map();
    this.circleCells = new Map();
  }

  /**
   * Clear all stored rects and circles for a new layout pass.
   *
   * @param {number} [width=0]
   * @param {number} [height=0]
   */
  reset(width = 0, height = 0) {
    this.width = Number(width) || 0;
    this.height = Number(height) || 0;
    this.rectCells.clear();
    this.circleCells.clear();
  }

  /**
   * Insert a screen-space rectangle `{ x, y, w, h }` into all overlapping cells.
   */
  insertRect(x, y, w, h) {
    if (
      !Number.isFinite(x) ||
      !Number.isFinite(y) ||
      !Number.isFinite(w) ||
      !Number.isFinite(h)
    ) {
      return;
    }
    const cs = this.cellSize;
    const minX = w >= 0 ? x : x + w;
    const maxX = w >= 0 ? x + w : x;
    const minY = h >= 0 ? y : y + h;
    const maxY = h >= 0 ? y + h : y;
    const minCx = Math.floor(minX / cs);
    const maxCx = Math.floor(maxX / cs);
    const minCy = Math.floor(minY / cs);
    const maxCy = Math.floor(maxY / cs);
    const rect = { x, y, w, h };

    for (let cx = minCx; cx <= maxCx; cx += 1) {
      for (let cy = minCy; cy <= maxCy; cy += 1) {
        const key = screenCellKey(cx, cy);
        let bucket = this.rectCells.get(key);
        if (!bucket) {
          bucket = [];
          this.rectCells.set(key, bucket);
        }
        bucket.push(rect);
      }
    }
  }

  /**
   * Insert a screen-space star circle `{ x: cx, y: cy, r }` into all overlapping cells.
   */
  insertCircle(cx, cy, r) {
    if (!Number.isFinite(cx) || !Number.isFinite(cy) || !Number.isFinite(r)) {
      return;
    }
    const cs = this.cellSize;
    const absR = Math.abs(r);
    const minCx = Math.floor((cx - absR) / cs);
    const maxCx = Math.floor((cx + absR) / cs);
    const minCy = Math.floor((cy - absR) / cs);
    const maxCy = Math.floor((cy + absR) / cs);
    const circle = { x: cx, y: cy, r };

    for (let gx = minCx; gx <= maxCx; gx += 1) {
      for (let gy = minCy; gy <= maxCy; gy += 1) {
        const key = screenCellKey(gx, gy);
        let bucket = this.circleCells.get(key);
        if (!bucket) {
          bucket = [];
          this.circleCells.set(key, bucket);
        }
        bucket.push(circle);
      }
    }
  }

  /**
   * Check whether `[x, x + w] x [y, y + h]` overlaps any inserted rectangle using
   * exact AABB padding semantics (`x < r.x + r.w + padX && x + w + padX > r.x && ...`).
   */
  overlapsRect(x, y, w, h, padX = 0, padY = 0) {
    if (this.rectCells.size === 0) return false;
    if (
      !Number.isFinite(x) ||
      !Number.isFinite(y) ||
      !Number.isFinite(w) ||
      !Number.isFinite(h)
    ) {
      return false;
    }
    const cs = this.cellSize;
    const px = Number(padX) || 0;
    const py = Number(padY) || 0;
    const minX = x - px;
    const maxX = x + w + px;
    const minY = y - py;
    const maxY = y + h + py;
    if (minX > maxX || minY > maxY) return false;

    const minCx = Math.floor(minX / cs);
    const maxCx = Math.floor(maxX / cs);
    const minCy = Math.floor(minY / cs);
    const maxCy = Math.floor(maxY / cs);

    for (let cx = minCx; cx <= maxCx; cx += 1) {
      for (let cy = minCy; cy <= maxCy; cy += 1) {
        const bucket = this.rectCells.get(screenCellKey(cx, cy));
        if (!bucket) continue;
        for (let i = 0; i < bucket.length; i += 1) {
          const r = bucket[i];
          if (
            x < r.x + r.w + px &&
            x + w + px > r.x &&
            y < r.y + r.h + py &&
            y + h + py > r.y
          ) {
            return true;
          }
        }
      }
    }
    return false;
  }

  /**
   * Check whether `[x, x + w] x [y, y + h]` covers any inserted circle's bounding box
   * (`x < p.x + p.r && x + w > p.x - p.r && y < p.y + p.r && y + h > p.y - p.r`).
   */
  coversCircle(x, y, w, h) {
    if (this.circleCells.size === 0) return false;
    if (
      !Number.isFinite(x) ||
      !Number.isFinite(y) ||
      !Number.isFinite(w) ||
      !Number.isFinite(h)
    ) {
      return false;
    }
    const cs = this.cellSize;
    const minX = w >= 0 ? x : x + w;
    const maxX = w >= 0 ? x + w : x;
    const minY = h >= 0 ? y : y + h;
    const maxY = h >= 0 ? y + h : y;
    const minCx = Math.floor(minX / cs);
    const maxCx = Math.floor(maxX / cs);
    const minCy = Math.floor(minY / cs);
    const maxCy = Math.floor(maxY / cs);

    for (let cx = minCx; cx <= maxCx; cx += 1) {
      for (let cy = minCy; cy <= maxCy; cy += 1) {
        const bucket = this.circleCells.get(screenCellKey(cx, cy));
        if (!bucket) continue;
        for (let i = 0; i < bucket.length; i += 1) {
          const p = bucket[i];
          if (
            x < p.x + p.r &&
            x + w > p.x - p.r &&
            y < p.y + p.r &&
            y + h > p.y - p.r
          ) {
            return true;
          }
        }
      }
    }
    return false;
  }
}
