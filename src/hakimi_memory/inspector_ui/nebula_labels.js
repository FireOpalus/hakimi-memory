/**
 * Screen-space callouts are navigation, never evidence. Their leader lines end
 * short of the cluster and do not enter the graph, hit testing or retrieval.
 */
import { el } from "./utils.js";
import { nameTopics } from "./topic_map.js";

const clamp = (n, lo, hi) => Math.max(lo, Math.min(hi, n));
const order = (a, b) => b.count - a.count || a.slot - b.slot;
const SUBCLUSTER_EXPAND_ZOOM = 1.28;

function medianCoord(list, key) {
  const values = [];
  for (const n of list) {
    if (Number.isFinite(n?.[key])) values.push(n[key]);
  }
  if (!values.length) return undefined;
  values.sort((a, b) => a - b);
  return values[Math.floor(values.length / 2)];
}

function targetKey(neb) {
  if (!neb || neb.key == null) return neb;
  return (neb.parentKey || neb.isSubCluster ? "sub:" : "neb:") + String(neb.key);
}

// Keep names such as "hakimi-sanctuary 1" and "hakimi-sanctuary 2" distinct.
// Split by code point, not by UTF-16 unit or an assumed number of pixels.
export function fitName(value, width, measure) {
  if (measure(value) <= width) return value;
  if (measure("…") > width) return "";
  const chars = [...value];
  const keep = Math.min(4, Math.floor(chars.length / 3));
  const tail = chars.splice(chars.length - keep);
  while (tail.length && measure("…" + tail.join("")) > width) tail.shift();
  const suffix = "…" + tail.join("");
  while (chars.length && measure(chars.join("") + suffix) > width) chars.pop();
  return chars.join("") + suffix;
}

// On a bent spiral arm, angular order alone can cross two leaders. Swapping
// the two assignments strictly shortens the sum of their distances.
function untangle(points) {
  const orientation = (a, b, c) => (b.x - a.x) * (c.y - a.y) - (b.y - a.y) * (c.x - a.x);
  const swapSlot = (a, b) => {
    [a.pinY, b.pinY] = [b.pinY, a.pinY];
    [a.top, b.top] = [b.top, a.top];
    [a.pinX, b.pinX] = [b.pinX, a.pinX];
    for (const p of [a, b]) p.left = p.sign < 0 ? p.pinX - p.w + 7 : p.pinX - 7;
  };
  for (let pass = 0; pass < points.length; pass++) {
    let changed = false;
    for (let i = 0; i < points.length; i++) {
      const a = points[i];
      for (const b of points.slice(i + 1)) {
        const u = { x: a.pinX, y: a.pinY }, v = { x: b.pinX, y: b.pinY };
        if (orientation(a, u, b) * orientation(a, u, v) < 0 &&
            orientation(b, v, a) * orientation(b, v, u) < 0) {
          swapSlot(a, b);
          changed = true;
        }
      }
    }
    if (!changed) break;
  }
}

export function sideLabels(width, height) {
  return (width >= 704 && width >= height * 1.02) || (width >= 475 && width >= height * 1.55);
}

export function nebulaKeywords(neb) {
  const name = String(neb.name || "").toLowerCase();
  return (Array.isArray(neb.terms) ? neb.terms : [])
    .filter(term => term && String(term).toLowerCase() !== name)
    .slice(0, 2).join(" · ");
}

export const nebulaTitle = name => name === "z1_migrated" ? "Z1 迁移记忆" : name;

// Build this small brightness map once per settled projection. A count of
// distinct topical centers alone misses bright outliers and elongated arms.
function starDensity(projected, { left, top, right, bottom }) {
  const cell = Math.max(12, (right - left) / 320, (bottom - top) / 320);
  const ix = x => Math.floor((x - left) / cell);
  const iy = y => Math.floor((y - top) / cell);
  const stride = ix(right) + 1;
  const weights = new Float32Array(stride * (iy(bottom) + 1));
  for (const p of projected || []) {
    if (!p.visible || p.sx < left || p.sy < top || p.sx > right || p.sy > bottom) continue;
    const kind = p.node.kind;
    weights[iy(p.sy) * stride + ix(p.sx)] += kind === "entity" ? 2 : kind === "event" ? 0.1 : 1;
  }
  return (x, y, w, h) => {
    let count = 0;
    for (let j = iy(y); j <= iy(y + h); j++) {
      for (let i = ix(x); i <= ix(x + w); i++) count += weights[j * stride + i];
    }
    return count;
  };
}

// Choose a nearby opening around each projected cluster. The denser side of
// a cluster, the other centers, and the binary all compete for the same space.
export function placeInlineLabels(items, bounds, measure, blocked, projected) {
  const { left, top, right, bottom } = bounds;
  const width = right - left, height = bottom - top;
  if (width < 215 || height < 148) return [];
  const density = starDensity(projected, bounds);
  const compact = width < 520 || height < 290;
  const font = compact ? 12 : 13;
  const maxWidth = Math.min(158, width * (compact ? 0.35 : 0.23));
  const limit = clamp(Math.floor(width * height / (compact ? 29000 : 51000)), 3, 14);
  const placed = [];
  for (const item of [...items].sort(order)) {
    const { x, y, rx, ry } = item;
    if (!item.count || x < left || x > right || y < top || y > bottom) continue;
    const title = fitName(item.name, maxWidth - 12, t => measure(t, font));
    const subLabel = compact ? "" : fitName(item.keywords || "", maxWidth, t => measure(t, 11));
    const w = Math.ceil(Math.max(measure(title, font) + 12, measure(subLabel, 11))) + 16;
    const h = subLabel ? 38 : 26;
    const sx = x < (left + right) / 2 ? -1 : 1;
    const sy = y < (top + bottom) / 2 ? -1 : 1;
    const dx = rx + w / 2, dy = ry + h / 2;
    let best = null;
    for (const [u, v] of [[0, sy], [sx, 0], [0.65 * sx, sy], [0, -sy], [0.65 * sx, -sy], [-sx, 0],
      [-0.65 * sx, sy], [0, 1.45 * sy], [1.25 * sx, 0]]) {
      const l = Math.round(x + dx * u - w / 2);
      const t = Math.round(y + dy * v - h / 2);
      if (l < left || t < top || l + w > right || t + h > bottom || blocked(l, t, w, h)) continue;
      if (placed.some(p => p.left < l + w + 7 && l < p.left + p.w + 7 &&
          p.top < t + h + 5 && t < p.top + p.h + 5)) continue;
      let cost = Math.hypot(u * dx, v * dy) + density(l, t, w, h) * 4;
      for (const q of items) {
        if (q === item) continue;
        const gx = Math.max(0, l - q.x, q.x - l - w) / q.rx;
        const gy = Math.max(0, t - q.y, q.y - t - h) / q.ry;
        cost += Math.max(0, 1.5 - Math.hypot(gx, gy)) * Math.sqrt(q.count) * 8;
      }
      if (!best || cost < best.cost) best = { left: l, top: t, cost };
    }
    if (best) placed.push({ ...item, ...best, title, subLabel, w, h, font, side: "inline", compact: !subLabel });
    if (placed.length === limit) break;
  }
  return placed;
}

// Rank the *labels* only. Nodes, topic membership and counts are untouched.
// Distribute by polar angle, so two similarly high clusters don't swap places
// as the force solver settles. Use the empty caps instead on portrait screens.
export function placeLabels(items, bounds, center, radius, measure, limitPerSide = Infinity) {
  const { left, top, right, bottom } = bounds;
  const width = right - left, height = bottom - top;
  if (height < 102 || width < 215) return [];
  const sides = sideLabels(width, height);
  const compact = sides && (width < 1060 || height < 440);
  const font = sides ? (compact ? 14 : width >= 1280 ? 17 : 16) : (width < 350 ? 13 : 14);
  const maxText = sides ? Math.min(260, width * .211) : Math.min(195, width * .43);
  const size = name => measure(name, font);
  const result = [];
  const mid = (left + right) / 2;
  for (const sign of [-1, 1]) {
    const group = [];
    for (const item of items) {
      const { x, y } = item;
      if (x < left || x > right || y < top || y > bottom || !item.count) continue;
      const dx = x - center.x, dy = y - center.y;
      const major = sides ? dx : dy;
      if ((major < 0 ? -1 : 1) !== sign) continue;
      const title = fitName(item.name, maxText, size);
      const countText = item.count.toLocaleString("zh-CN") + " 个节点";
      let subLabel = countText;
      if (item.parentName) {
        if (sides && !compact) {
          const suffix = " · " + countText;
          const avail = Math.max(0, maxText - measure(suffix, 13));
          const clippedParent = avail > 0 ? fitName(item.parentName, avail, t => measure(t, 13)) : "";
          subLabel = clippedParent ? clippedParent + suffix : countText;
        } else {
          subLabel = item.parentName + " · " + countText;
        }
      }
      const subW = sides && !compact && item.parentName ? Math.ceil(measure(subLabel, 13)) : 0;
      const w = Math.max(sides ? 96 : 50, Math.ceil(size(title)) + (sides ? 31 : 14), subW ? subW + 31 : 0);
      group.push({ ...item, title, subLabel, sign, font, w, h: 44, angle: Math.atan2(sides ? dy : dx, Math.abs(major)) });
    }
    group.sort(order);
    if (sides) {
      const cap = Math.floor(height / (compact ? 48 : 54));
      const shown = group.slice(0, Math.min(cap, limitPerSide)).sort((a, b) => a.angle - b.angle);
      const lane = [];
      const laneWidth = Math.max(...shown.map(p => p.w), 0);
      const spread = height / 2 - Math.min(44, (height - 46 * shown.length) / 2 + 21);
      let previous = top - 24;
      for (const [i, p] of shown.entries()) {
        const step = shown.length === 1 ? 0 : 2 * i / (shown.length - 1) - 1;
        const middle = (top + bottom) / 2;
        // A sparsely populated replay should not stretch just two labels to
        // opposite edges. Reserve enough room for the rest of the column.
        const y = shown.length <= 3
          ? clamp(p.y + (compact ? 0 : 10), previous + 47, bottom - 23 - 47 * (shown.length - i - 1))
          : middle + step * spread;
        previous = y;
        const k = (y - middle) / Math.max(spread, 1);
        const reach = Math.min(width * .38, radius + 54) * (1 - .19 * Math.min(1, k * k));
        const pinX = mid + sign * Math.min(reach, width / 2 - laneWidth + 6);
        const pinY = y - (compact ? 0 : 10);
        lane.push({ ...p, compact, side: sign < 0 ? "left" : "right",
          left: sign < 0 ? pinX - p.w + 7 : pinX - 7, top: y - 22, pinX, pinY });
      }
      untangle(lane);
      result.push(...lane.sort((a, b) => a.top - b.top));
    } else {
      const shown = [];
      let room = width;
      for (const p of group) {
        if (p.w > room) continue;
        shown.push(p);
        room -= p.w + 4;
        if (shown.length >= Math.min(limitPerSide, width < 540 ? 4 : 6)) break;
      }
      shown.sort((a, b) => a.angle - b.angle);
      const gap = Math.min(32, (room + 4) / (shown.length + 1));
      let x = left + (room + 4 - gap * (shown.length - 1)) / 2;
      for (const p of shown) {
        const pinX = x + p.w / 2;
        const k = (pinX - mid) * 2 / width;
        const inset = Math.min(68, Math.max(0, height - 180) * .16) * k * k;
        const y = sign < 0 ? top + 22 + inset : bottom - 22 - inset;
        result.push({ ...p, compact: true, side: sign < 0 ? "top" : "bottom",
          left: x, top: y - 22, pinX, pinY: y - sign * 16 });
        x += p.w + 4 + gap;
      }
    }
  }
  return result;
}

export function summarizeNebulae(graph, nebulae, zoom = 1) {
  const groups = new Map(nebulae.map((neb, slot) => [neb.key, {
    neb, slot, name: nebulaTitle(neb.name), count: 0, facts: [], suns: [],
  }]));
  const expandSubClusters = Number.isFinite(zoom) && zoom >= SUBCLUSTER_EXPAND_ZOOM;
  const subBuckets = new Map();
  if (expandSubClusters) {
    for (const neb of nebulae) {
      if (!Array.isArray(neb.subClusters) || neb.subClusters.length < 2) continue;
      const list = [];
      const byKey = new Map();
      const byId = new Map();
      for (const [idx, sub] of neb.subClusters.entries()) {
        if (!sub) continue;
        const sg = {
          sub,
          key: sub.key,
          slot: Number.isInteger(sub.slot) ? sub.slot : idx,
          name: sub.name,
          count: 0,
          facts: [],
          suns: [],
          members: [],
        };
        list.push(sg);
        if (sub.key != null) byKey.set(sub.key, sg);
        if (sub.memberIds && typeof sub.memberIds[Symbol.iterator] === "function") {
          for (const id of sub.memberIds) byId.set(id, sg);
        } else if (Array.isArray(sub.members)) {
          for (const m of sub.members) {
            if (m?.id != null) byId.set(m.id, sg);
          }
        }
      }
      if (list.length >= 2) subBuckets.set(neb.key, { list, byKey, byId });
    }
  }
  for (const n of graph.nodes) {
    const g = groups.get(n.nebulaTopic);
    if (!g || !graph.isNodeVisible(n)) continue;
    g.count++;
    if (n.kind === "fact") g.facts.push(n);
    if (n.galaxyRole === "sun") g.suns.push(n);
    const bucket = subBuckets.get(n.nebulaTopic);
    if (bucket) {
      const sg = (n.nebulaSubTopic != null ? bucket.byKey.get(n.nebulaSubTopic) : null) || bucket.byId.get(n.id);
      if (sg) {
        sg.count++;
        sg.members.push(n);
        if (n.kind === "fact") sg.facts.push(n);
        if (n.galaxyRole === "sun") sg.suns.push(n);
      }
    }
  }
  for (const g of groups.values()) g.neb.shownCount = g.count;
  const items = [...groups.values()].filter(g => g.count);
  // Today's distinguishing term may not have been said yet during playback.
  if (graph.asOfTs !== null) nameTopics(items, n => graph.getNodeTemporalState(n).activeAtTime);
  for (const g of items) {
    g.neb.historicalTitle = graph.asOfTs === null ? null : g.name;
    g.wx = medianCoord(g.suns, "x") ?? g.neb.x;
    g.wy = medianCoord(g.suns, "y") ?? g.neb.y;
  }
  if (!expandSubClusters || !subBuckets.size) return items;

  const result = [];
  let expandedAny = false;
  for (const g of items) {
    const bucket = subBuckets.get(g.neb.key);
    if (!bucket) {
      result.push(g);
      continue;
    }
    for (const sg of bucket.list) sg.sub.shownCount = sg.count;
    const visibleSubs = bucket.list.filter(sg => sg.count > 0);
    if (visibleSubs.length < 2) {
      result.push(g);
      continue;
    }
    expandedAny = true;
    if (graph.asOfTs !== null) {
      nameTopics(visibleSubs, n => graph.getNodeTemporalState(n).activeAtTime);
    }
    const parentName = g.name;
    for (const sg of visibleSubs) {
      const sub = sg.sub;
      sub.historicalTitle = graph.asOfTs === null ? null : sg.name;
      const wx = medianCoord(sg.suns, "x") ?? medianCoord(sg.members, "x") ?? sub.x ?? g.wx;
      const wy = medianCoord(sg.suns, "y") ?? medianCoord(sg.members, "y") ?? sub.y ?? g.wy;
      const subTarget = {
        key: sub.key,
        parentKey: sub.parentKey || g.neb.key,
        parentName,
        name: sg.name,
        hue: Number.isFinite(sub.hue) ? sub.hue : g.neb.hue,
        x: Number.isFinite(sub.x) ? sub.x : wx,
        y: Number.isFinite(sub.y) ? sub.y : wy,
        rx: Number.isFinite(sub.rx) ? sub.rx : Math.max(85, (g.neb.rx || 160) * 0.52),
        ry: Number.isFinite(sub.ry) ? sub.ry : Math.max(75, (g.neb.ry || 140) * 0.52),
        memberIds: sub.memberIds || null,
        isSubCluster: true,
      };
      result.push({
        neb: subTarget,
        sub,
        parentNeb: g.neb,
        slot: sg.slot,
        name: sg.name,
        parentName,
        count: sg.count,
        facts: sg.facts,
        suns: sg.suns,
        wx,
        wy,
        isSubCluster: true,
      });
    }
  }
  if (!expandedAny) return items;
  result.forEach((item, slot) => { item.slot = slot; });
  return result;
}

export function drawNebulaLeader(ctx, p, dark, active, opacity) {
  const { pinX, pinY, x, y, sign, side } = p;
  const lateral = side === "left" || side === "right";
  const d = Math.hypot(pinX - x, pinY - y);
  if (d < 28) return;
  const gap = Math.min(d * .35, p.compact ? 18 : 32);
  const tx = x + (pinX - x) * gap / d, ty = y + (pinY - y) * gap / d;
  const tint = a => "hsla(" + p.neb.hue + ", " + (dark ? "68%, 76%, " : "55%, 32%, ") + a + ")";
  const ink = ctx.createLinearGradient(pinX, pinY, tx, ty);
  ink.addColorStop(0, tint(.77));
  ink.addColorStop(.65, tint(active ? .78 : .27));
  ink.addColorStop(1, tint(.58));
  ctx.save();
  ctx.globalAlpha = opacity;
  ctx.strokeStyle = ink;
  ctx.lineWidth = active ? 1.65 : 1;
  ctx.lineJoin = ctx.lineCap = "round";
  ctx.beginPath();
  ctx.moveTo(pinX, pinY);
  if (lateral) ctx.lineTo(pinX - sign * Math.min(d * .22, 36), pinY);
  else ctx.lineTo(pinX, pinY - sign * 9);
  ctx.lineTo(tx, ty);
  ctx.stroke();
  ctx.beginPath();
  ctx.arc(tx, ty, active ? 4.5 : 2.75, 0, Math.PI * 2);
  ctx.fillStyle = dark ? "#0b172a" : "#fffdf6";
  ctx.fill();
  ctx.strokeStyle = tint(.95);
  ctx.stroke();
  ctx.restore();
}

// Keep each button alive across frames so keyboard focus and pointer targets
// survive a new projection. Both renderers own their own root and camera.
export function createNebulaCaptions(root, preview, activate) {
  const buttons = new Map();
  function ensureButton(neb) {
    const key = targetKey(neb);
    const existing = buttons.get(key);
    if (existing) {
      existing.target = neb;
      return existing.btn;
    }
    const entry = { btn: null, target: neb };
    const btn = el("button", {
      type: "button", className: "nebula-caption",
      onPointerenter: () => preview(entry.target), onPointerleave: () => preview(null),
      onFocus: () => preview(entry.target), onBlur: () => preview(null),
      onClick: () => { preview(null); activate(entry.target); },
    }, el("span"), el("small"));
    entry.btn = btn;
    root.append(btn);
    buttons.set(key, entry);
    return btn;
  }

  function update(placements, active) {
    const shownKeys = new Set(placements.map(p => targetKey(p.neb)));
    for (const [k, entry] of buttons) {
      if (shownKeys.has(k)) continue;
      if (active && targetKey(active) === k) preview(null);
      entry.btn.remove();
      buttons.delete(k);
    }
    for (const p of placements) {
      const btn = ensureButton(p.neb);
      const countDesc = p.count.toLocaleString("zh-CN") + " 个节点";
      const fullDesc = p.parentName ? p.parentName + " · " + countDesc : countDesc;
      const desc = p.side === "inline" ? p.subLabel : p.subLabel || fullDesc;
      btn.dataset.side = p.side;
      btn.dataset.lod = p.isSubCluster ? "sub" : "neb";
      btn.classList.toggle("compact", p.compact);
      btn.style.setProperty("--topic-hue", p.neb.hue);
      btn.style.fontSize = p.font + "px";
      btn.style.width = p.w + "px";
      btn.style.transform = "translate(" + Math.round(p.left) + "px," + Math.round(p.top) + "px)";
      btn.children[0].textContent = p.title;
      btn.children[1].textContent = desc;
      btn.title = p.name + " · " + fullDesc;
      btn.setAttribute("aria-label", "放大 " + btn.title);
    }
    return shownKeys;
  }

  function reset() {
    buttons.clear();
    root.replaceChildren();
    root.hidden = true;
  }
  return { update, reset };
}

export function mountNebulaLabels(graph, root, more) {
  let state, items = [], placements = [], frame = "", menuKey = "";
  let menuItems = [], activate = null;
  let lastZoom = 1, expandedTier = false, hasSubClusters = false;
  const captions = createNebulaCaptions(root, preview, neb => graph.flyToNebula(neb));
  more.addEventListener("change", () => {
    const item = menuItems.find(g => String(g.slot) === more.value);
    more.selectedIndex = 0;
    if (item) activate?.(item.neb);
  });
  function updateMenu(all, shownKeys, fly) {
    const rest = all.filter(g => !shownKeys.has(targetKey(g.neb))).sort(order);
    menuItems = rest;
    activate = fly;
    more.hidden = !rest.length;
    const key = JSON.stringify(rest.map(g => [g.slot, g.name, g.parentName || "", g.count]));
    if (menuKey === key) return;
    menuKey = key;
    if (!rest.length) {
      more.replaceChildren();
      return;
    }
    more.title = "定位其余 " + rest.length + " 个星云";
    more.setAttribute("aria-label", more.title);
    more.replaceChildren(el("option", { text: "+" + rest.length, value: "", disabled: true, selected: true }),
      ...rest.map(g => el("option", {
        value: g.slot,
        text: (g.parentName ? g.name + " · " + g.parentName : g.name) + " · " + g.count + " 个节点",
      })));
  }
  // Both projections share the overflow picker, but have different cameras.
  graph.callbacks.onSkyCaptions = (all, shown, fly) => {
    if (!all) more.hidden = true;
    else updateMenu(all, shown, fly);
  };
  function preview(neb) {
    if (graph.hoveredNebula === neb) return;
    graph.hoveredNebula = neb;
    graph._requestRender();
  }
  function reset() {
    preview(null);
    captions.reset();
    menuKey = "";
    menuItems = [];
    activate = null;
    more.hidden = true;
    more.replaceChildren();

    state = null;
    items = placements = [];
    frame = "";
    lastZoom = 1;
    expandedTier = false;
    hasSubClusters = false;
  }
  function refresh(zoom = lastZoom) {
    if (state !== graph.galaxyState) reset();
    state = graph.galaxyState;
    lastZoom = Number.isFinite(zoom) ? zoom : 1;
    expandedTier = lastZoom >= SUBCLUSTER_EXPAND_ZOOM;
    items = state?.nebulae?.length ? summarizeNebulae(graph, state.nebulae, lastZoom) : [];
    hasSubClusters = items.some(g => Boolean(g.isSubCluster));
    frame = "";
    if (graph.hoveredNebula) {
      const hovKey = targetKey(graph.hoveredNebula);
      const match = items.find(g => targetKey(g.neb) === hovKey);
      if (match) graph.hoveredNebula = match.neb;
      else preview(null);
    }
  }
  graph.callbacks.onNebulaFrame = (ctx, bounds, zoom, dark, quiet, blocked) => {
    const nextTier = zoom >= SUBCLUSTER_EXPAND_ZOOM;
    if (state !== graph.galaxyState || nextTier !== expandedTier) {
      refresh(zoom);
    } else {
      lastZoom = zoom;
    }
    const { cam } = graph;
    const fadeCeiling = hasSubClusters ? 2.15 : 1.85;
    const hidden = !graph.externalLabels || !items.length || zoom >= fadeCeiling || graph.xrayMode || graph.onlyIssues || !!graph.selectedId;
    const wasHidden = root.hidden;
    if (root.hidden !== hidden) root.hidden = hidden;
    if (hidden) {
      if (!more.hidden) more.hidden = true;
      if (!wasHidden && graph.externalLabels && graph.hoveredNebula && !graph.nebulaHitTargets?.length) {
        preview(null);
      }
      return;
    }
    const hasVisibleKnowledge =
      typeof graph._frameHasVisibleKnowledge === "boolean"
        ? graph._frameHasVisibleKnowledge
        : graph.nodes.some(
            (n) =>
              (n.zone === 4 || n.kind === "knowledge_card" || n.kind === "knowledge_doc") &&
              graph.isNodeVisible(n)
          );
    const ringOuterR =
      graph.showKnowledgeRing &&
      !graph.atlas?.enabled &&
      graph.galaxyState?.knowledgeRing?.outerR > 0 &&
      hasVisibleKnowledge
        ? graph.galaxyState.knowledgeRing.outerR
        : 0;
    const activeOuterR = Math.max(graph.chartRadius || 0, ringOuterR);
    const key = [cam.x, cam.y, cam.scale, activeOuterR, bounds.left, bounds.right, bounds.top, bounds.bottom].join("/");
    if (key !== frame) {
      frame = key;
      const data = items.map(g => ({ ...g, ...graph.worldToScreen(g.wx, g.wy) }));
      const measure = (text, size) => graph._measureTextWidth(ctx, "600 " + size + 'px -apple-system,"PingFang SC",sans-serif', text);
      placements = placeLabels(data, bounds, cam, activeOuterR * cam.scale, measure);
      updateMenu(items, captions.update(placements, graph.hoveredNebula), neb => {
        preview(null);
        graph.flyToNebula(neb);
      });
    }
    const complete = placements.length === items.length;
    if (more.hidden !== complete) more.hidden = complete;
    const fade = Math.min(1, (fadeCeiling - zoom) / .45);
    const alpha = String(fade * (quiet ? .43 : 1));
    if (root.style.opacity !== alpha) root.style.opacity = alpha;
    root.classList.toggle("previewing", !!graph.hoveredNebula);
    const hoveredKey = graph.hoveredNebula ? targetKey(graph.hoveredNebula) : null;
    for (const p of placements) {
      const active = hoveredKey !== null && hoveredKey === targetKey(p.neb);
      const opacity = graph.hoveredNebula && !active ? .25 : Number(alpha);
      drawNebulaLeader(ctx, p, dark, active, opacity);
      blocked.push({ x: p.left, y: p.top, w: p.w, h: p.h });
    }
  };
  return { refresh, reset };
}
