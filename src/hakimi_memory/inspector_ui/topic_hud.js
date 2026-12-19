/** Accessible controls and on-chart captions for the alternate topic layout. */
import { el } from "./utils.js";

// Big groups have the least freedom to move. Give their captions the first
// choice, then try the remaining gaps around smaller disks.
export function captionPositions(points, bounds) {
  const boxes = [];
  const clamp = (v, min, max) => Math.max(min, Math.min(max, v));
  for (const p of points) {
    const d = p.r + 11;
    const side = p.r + p.w / 2 + 2;
    const slots = [[0, d], [0, -d], [0, p.r - 9], [0, 9 - p.r],
      [-side, 0], [side, 0], [0, 0]];
    for (const x of [-0.52, 0.52, -0.88, 0.88]) {
      const y = Math.sqrt(1 - x*x);
      slots.push([d*x, d*y], [d*x, -d*y]);
    }
    // The last few very small groups can be hemmed in on narrow screens.
    // Only use an outer slot when all the close ones overlap another caption.
    const close = slots.length;
    for (const y of [d+22, -d-22, 0]) {
      for (const x of [0, -side, side]) slots.push([x, y]);
    }
    let best = null;
    for (let slot = 0; slot < slots.length; slot++) {
      if (slot === close && best) break;
      const [dx, dy] = slots[slot];
      const x = Math.round(clamp(p.x + dx, bounds.left + p.w/2, bounds.right - p.w/2));
      const y = Math.round(clamp(p.y + dy, bounds.top + 15, bounds.bottom - 15));
      const overlap = boxes.some(b => Math.abs(x-b.x) < (p.w+b.w)/2 + 2 && Math.abs(y-b.y) < 31);
      if (overlap) continue;
      let loss = Math.abs(y - p.y - d) * 0.08 + Math.abs(x - p.x) * 0.25;
      if (dy < 0) loss += 1;
      for (const q of points) {
        const dist = Math.hypot(Math.max(0, Math.abs(x - q.x) - p.w/2), Math.max(0, Math.abs(y - q.y) - 10));
        loss += Math.max(0, q.r - dist) * (p === q ? 1 : 2);
      }
      if (!best || best.loss > loss) best = { x, y, w: p.w, btn: p.btn, loss };
      if (!loss) break;
    }
    // At very small zoom or very short viewports the picker is always available.
    if (best) boxes.push(best);
  }
  return boxes;
}

export function createTopicHud(graph, choose) {
  const $ = id => document.getElementById(id);
  const bar = $("map-layout"), info = $("topic-info"), picker = $("topic-picker");
  const labels = $("topic-labels"), back = $("topic-back"), tools = $("topic-tools");
  const orbit = $("layout-orbit"), topics = $("layout-topics");
  const atlas = graph.atlas;
  const buttons = new Map();
  let busy = false;
  let frame = "";
  orbit.addEventListener("click", () => choose(false));
  topics.addEventListener("click", () => choose(true));
  picker.addEventListener("change", () => choose(true, picker.value || null));
  back.addEventListener("click", () => choose(true));

  function showInfo(text) {
    info.hidden = !text;
    info.textContent = text;
  }

  function preview(g) {
    if (!atlas.overview) return;
    atlas.preview = g;
    if (g) {
      const extras = g.total - g.visible;
      const refs = [...(atlas.flows?.get(g)?.values() || [])].reduce((s, n) => s + n, 0);
      const parts = [g.name, g.visible + " 个节点"];
      if (extras) parts.push("另有 " + extras + " 个共享节点");
      if (refs) parts.push(refs + " 条跨组引用");
      showInfo(parts.join("  ·  "));
    } else {
      showInfo("");
    }
    graph._requestRender();
  }

  function caption(g) {
    return el("button", {
      type: "button", className: "topic-caption", onClick: () => choose(true, g.key),
      onPointerenter: () => preview(g), onPointerleave: () => preview(null),
      onFocus: () => preview(g), onBlur: () => preview(null),
    }, el("span", { className: "topic-name" }), el("span", { className: "topic-count mono" }));
  }

  function sync() {
    frame = "";
    orbit.setAttribute("aria-pressed", String(!atlas.enabled && !busy));
    topics.setAttribute("aria-pressed", String(atlas.enabled || busy));
    topics.setAttribute("aria-busy", String(busy));
    tools.hidden = !atlas.enabled || busy;
    $("label-tools").hidden = atlas.enabled || busy;
    labels.hidden = !atlas.overview || busy;
    back.hidden = !atlas.focus;
    if (busy) showInfo("正在按已有向量整理话题…");
    else if (atlas.focus) {
      const g = atlas.focus;
      const shared = g.total - g.visible;
      const extra = [...atlas.context].filter(id => graph.isNodeVisible(graph.nodeById.get(id))).length;
      const parts = [g.total + " 个节点"];
      if (shared) parts.push("含 " + shared + " 个共享节点");
      if (extra) parts.push("另显示 " + extra + " 个关联节点");
      showInfo(parts.join("  ·  "));
    } else if (!atlas.preview) showInfo("");
    if (!atlas.enabled) {
      buttons.clear();
      labels.replaceChildren();
      picker.replaceChildren();
      return;
    }
    const groups = atlas.index.groups;
    for (const [g, btn] of buttons) {
      if (!groups.includes(g) || !atlas.overview || !g.visible) {
        btn.remove();
        buttons.delete(g);
      }
    }
    const all = el("option", { value: "", text: "全部话题 · " + atlas.index.count });
    picker.replaceChildren(all);
    for (const g of groups) {
      if (!g.total && g !== atlas.focus) continue;
      picker.append(el("option", { value: g.key, text: g.name + " · " + g.total }));
      if (!atlas.overview || !g.visible) continue;
      if (!buttons.has(g)) {
        const btn = caption(g);
        btn.style.setProperty("--topic-hue", g.hue);
        buttons.set(g, btn);
        labels.append(btn);
      }
      const btn = buttons.get(g);
      btn.hidden = false;
      btn.children[0].textContent = g.name;
      btn.children[1].textContent = String(g.visible);
      btn.title = [...new Set([g.name, ...g.terms])].join(" · ") + "\n展开查看 " + g.total + " 个节点";
      btn.setAttribute("aria-label", "展开" + g.name + "，共 " + g.total + " 个节点");
    }
    picker.value = atlas.focus?.key || "";
    graph._requestRender();
  }

  graph.callbacks.onTopicFrame = (quiet, cam) => {
    if (labels.hidden || !buttons.size) return;
    labels.classList.toggle("quiet", quiet);
    const ins = graph.viewportInsets;
    const key = [cam.x, cam.y, cam.scale, graph.width, graph.height, graph.fitScale,
      ins.left, ins.top, ins.right, ins.bottom].join("/");
    if (key === frame) return;
    frame = key;
    const mobile = graph.width <= 760;
    const zoomed = cam.scale > graph.fitScale * 1.55;
    const points = [];
    const bounds = {
      left: ins.left > 16 ? ins.left : 4, right: graph.width - (ins.right > 16 ? ins.right : 4),
      top: ins.top, bottom: graph.height - ins.bottom,
    };
    for (const [g, btn] of buttons) {
      if (!g.place || !g.visible) { btn.hidden = true; continue; }
      const { x, y, r } = g.place;
      const cx = x * cam.scale + cam.x, cy = y * cam.scale + cam.y;
      const radius = r * cam.scale;
      if (cx < 0 || cx > graph.width || cy < bounds.top || cy > bounds.bottom ||
          (zoomed && cy + radius > bounds.bottom)) {
        btn.hidden = true;
        continue;
      }
      const narrow = !zoomed && (mobile || radius < 43);
      btn.hidden = false;
      btn.classList.toggle("narrow", narrow);
      points.push({ x: cx, y: cy, r: radius, btn });
    }
    for (const p of points) p.w = p.btn.offsetWidth + 2;
    const boxes = captionPositions(points, bounds);
    for (const p of points) p.btn.hidden = !boxes.some(b => b.btn === p.btn);
    for (const { x, y, btn } of boxes) {
      btn.style.transform = "translate(-50%, -50%) translate(" + x + "px," + y + "px)";
    }
  };

  function inset({ top, left, right }, banner) {
    const edge = banner.hidden ? top : banner.getBoundingClientRect().bottom;
    const width = window.innerWidth;
    const center = Math.max(0, (width + left - right) / 2);
    bar.style.left = info.style.left = center + "px";
    bar.style.top = (edge + 9) + "px";
    // The bar's client rect can still be at the old top during a rotation.
    const bottom = Math.ceil(edge + 9 + bar.offsetHeight);
    info.style.top = (bottom + 6) + "px";
    return Math.max(top, bottom + (atlas.focus ? 29 : 5));
  }

  function badges(node, container) {
    if (!atlas.enabled || !container || node.zone !== 2) return;
    for (const g of atlas.index.byNode.get(node.id) || []) {
      container.append(el("button", {
        type: "button", className: "topic-link", title: "在话题中查看 · " + g.name,
        text: g.name, onClick: () => choose(true, g.key),
      }));
    }
  }

  return {
    inset, badges,
    update() { atlas.preview = null; atlas.refresh(graph); sync(); },
    busy(value) { busy = value; sync(); },
    reset() { busy = false; sync(); },
  };
}
