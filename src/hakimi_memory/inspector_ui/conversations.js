/** Private raw turn paths. The index contains only turns visible at the current time. */
import { badge, clear, el, formatTimestamp, truncateText } from "./utils.js";
import { loadVerbatim } from "./episode_threads.js";

const stamp = ts => formatTimestamp(ts).slice(5, 16);
const eventNode = id => "event:" + id;
const hub = id => "conversation:" + id;
const PAGE = 16;

export function conversationIndex(paths, cutoff = null) {
  const all = new Map(), byTurn = new Map();
  for (const path of paths || []) {
    const turns = [];
    let previous = false, latest = -Infinity;
    for (const t of path.turns) {
      if (cutoff !== null && t.created_at > cutoff) { previous = false; continue; }
      turns.push({ ...t, linked: previous && t.linked });
      latest = Math.max(latest, t.created_at);
      previous = true;
    }
    if (!turns.length) continue;
    const item = { ...path, turns, latest };
    all.set(path.id, item);
    turns.forEach((t, i) => byTurn.set(t.id, { path: item, i }));
  }
  const sorted = [...all.values()].sort((a, b) => b.latest - a.latest || b.turns.length - a.turns.length);
  return { all, byTurn, sorted };
}

export function createConversationController({ graph, select, api, detailReq, body, title, badges }) {
  let index = conversationIndex([]);
  let anchor = null, expanded = null, whole = false;
  const snippet = t => graph.nodeById.get(eventNode(t.id))?.text?.trim() || "";
  const heading = path => snippet(path.turns[0]) || path.source_badge + " · " + stamp(path.turns[0].created_at);

  function reset() {
    anchor = expanded = null;
    whole = false;
    if (graph.episodeFocus?.raw) graph.setEpisodeFocus(null);
  }

  function update(paths, cutoff) {
    index = conversationIndex(paths, cutoff);
    if (!index.byTurn.has(anchor)) reset();
    if (!index.byTurn.has(expanded)) expanded = null;
  }

  function open(path, i = 0, expand = false) {
    if (index.byTurn.get(anchor)?.path !== path) whole = false;
    anchor = path.turns[i].id;
    expanded = expand ? anchor : null;
    select(hub(path.id));
    const target = body.querySelector(".ct-reader [aria-expanded=true]") || body.querySelector(".ct-reader .et-turn");
    target?.focus({ preventScroll: true });
  }

  function directory(needle, list, count, close) {
    const rows = document.createDocumentFragment();
    let n = 0;
    for (const path of index.sorted) {
      const found = needle ? path.turns.findIndex(t =>
        [graph.nodeById.get(eventNode(t.id))?.preview, stamp(t.created_at), path.source_badge]
          .some(v => v?.toLocaleLowerCase().includes(needle))) : 0;
      if (found < 0) continue;
      const label = heading(path);
      const match = path.turns[found];
      const preview = snippet(match);
      const detail = preview.toLocaleLowerCase().includes(needle)
        ? preview : graph.nodeById.get(eventNode(match.id))?.preview;
      rows.append(el("button", {
        type: "button", className: "dialogue-entry ct-entry",
        "aria-current": graph.selectedId === hub(path.id) ? "true" : null,
        onClick: () => { close(); open(path, found, Boolean(needle)); },
      },
        el("span", { className: "dialogue-entry-prompt", text: label }),
        needle && detail && detail !== label
          ? el("span", { className: "et-match", text: `第 ${found+1} 轮 · ${detail}` }) : null,
        el("span", { className: "dialogue-entry-info" },
          el("span", { className: "ct-source", text: path.source_badge.replace(/[\[\]]/g, "") }),
          el("span", { className: "dialogue-entry-follow", text: `${path.turns.length} 轮` }),
          el("time", { text: stamp(path.latest) })
        )
      ));
      n++;
    }
    count.textContent = needle ? `${n} / ${index.all.size} 个会话` : `${n} 个会话 · ${index.byTurn.size} 轮`;
    list.replaceChildren(n ? rows : el("div", { className: "dialogue-empty", text: "没有匹配的会话" }));
    list.scrollTop = 0;
  }

  function nav(label, target, onClick, className = "") {
    return el("button", {
      type: "button", className: "et-link " + className, text: label, disabled: !target,
      onClick: () => { if (target) onClick(); },
    });
  }

  function navigation(node) {
    const found = index.byTurn.get(node.raw_id);
    if (!found) return;
    const { path, i } = found;
    const { turns } = path;
    const bar = el("div", { className: "ct-nav" },
      el("div", { className: "et-head" },
        nav(`查看会话 · ${i+1}/${turns.length}`, true, () => open(path, i, true), "ct-open"),
        nav("上一轮", turns[i].linked, () => select(eventNode(turns[i-1].id)), "ct-prev"),
        nav("下一轮", turns[i+1]?.linked, () => select(eventNode(turns[i+1].id)), "ct-next")
      )
    );
    if ((i && !turns[i].linked) || (turns[i+1] && !turns[i+1].linked)) {
      bar.append(el("p", { className: "et-note", text: "这里的前后关系不确定，可在会话中分段查看。" }));
    }
    body.append(bar);
  }

  function reader(path) {
    const turns = path.turns;
    const pos = index.byTurn.get(anchor);
    const i = pos?.path === path ? pos.i : 0;
    const start = Math.floor(i / PAGE) * PAGE;
    const end = Math.min(turns.length, start + PAGE);
    anchor = turns[i].id;
    if (index.byTurn.get(expanded)?.path !== path) expanded = null;

    title.textContent = truncateText(heading(path), 42);
    badges.replaceChildren(badge("原话会话", "badge-accent"), badge(path.source_badge),
      badge(`${turns.length} 轮 · ${path.order === "steps" ? "按步骤" : "按时间"}`));
    const reader = el("div", { className: "ct-reader" });
    const toggleMap = turns.length > PAGE ? nav(whole ? "本页" : "全链", true, () => {
      whole = !whole;
      toggleMap.textContent = whole ? "本页" : "全链";
      toggleMap.setAttribute("aria-pressed", String(whole));
      focus();
      graph.flyToNode(hub(path.id));
    }, "ct-whole") : null;
    if (toggleMap) {
      toggleMap.setAttribute("aria-pressed", String(whole));
      toggleMap.setAttribute("aria-label", "在星图中显示整场会话");
    }
    const head = el("div", { className: "et-reader-head ct-reader-head" },
      el("div", { className: "et-head" },
        el("span", { text: `第 ${start+1}–${end} 轮` }),
        nav("上一页", start > 0, () => open(path, start-PAGE), "ct-older"),
        nav("下一页", end < turns.length, () => open(path, end), "ct-newer"),
        end < turns.length
          ? nav("最新", true, () => open(path, turns.length-1, true), "ct-last")
          : start > 0 ? nav("开头", true, () => open(path), "ct-first") : null,
        toggleMap,
      )
    );
    reader.append(head);
    if (graph.truncatedEvents) {
      reader.append(el("p", { className: "et-note", text: "这里只显示已加载的原话。将星图规模设为「不限」可查看全部。" }));
    }
    const timeline = el("ol", { className: "et-timeline", "aria-label": "按顺序阅读原话" });
    reader.append(timeline);
    body.append(reader);
    body.scrollTop = 0;

    const focus = () => {
      const numbers = new Map();
      const nodes = new Set([hub(path.id)]);
      const from = whole ? 0 : turns[start].linked ? start-1 : start;
      const to = whole ? turns.length : turns[end]?.linked ? end+1 : end;
      for (let k = from; k < to; k++) {
        const id = eventNode(turns[k].id);
        if (!whole || (k >= start && k < end)) numbers.set(id, String(k+1));
        nodes.add(id);
      }
      graph.setEpisodeFocus({ raw: true, ids: new Set([path.id]), exclusive: true,
        nodes, numbers, current: expanded ? eventNode(expanded) : null });
    };

    let day = "", reveal = null;
    for (let k = start; k < end; k++) {
      const t = turns[k];
      const date = formatTimestamp(t.created_at).slice(0, 10);
      const split = k > 0 && !t.linked;
      const row = el("li", { className: split ? "ct-break" : "" });
      if (day !== date || split) {
        row.append(el("div", { className: "ct-date",
          text: [day !== date ? date : "", split ? "前后关系未确认" : ""].filter(Boolean).join(" · ") }));
        day = date;
      }
      const target = el("div", { className: "et-raw", hidden: true });
      const button = el("button", {
        type: "button", className: "et-turn", "aria-expanded": "false",
      },
        el("span", { className: "et-meta" },
          el("span", { text: `第 ${k+1} 轮` }),
          el("time", { text: formatTimestamp(t.created_at).slice(11, 16) }),
          t.step != null ? el("span", { text: `步骤 ${t.step}` }) : null
        ),
        el("span", { className: "et-preview", text: snippet(t) || "读取这轮原话" })
      );
      row.append(button, target);
      timeline.append(row);
      const toggle = () => {
        detailReq.cancel();
        const old = timeline.querySelector('[aria-expanded="true"]');
        if (old) {
          old.setAttribute("aria-expanded", "false");
          old.nextElementSibling.hidden = true;
          clear(old.nextElementSibling);
        }
        anchor = t.id;
        expanded = old === button ? null : t.id;
        focus();
        if (expanded === null) return;
        button.setAttribute("aria-expanded", "true");
        target.hidden = false;
        loadVerbatim(t, target, { api, detailReq, select, current: () => expanded === t.id });
        const top = Math.max(body.getBoundingClientRect().top, head.getBoundingClientRect().bottom);
        body.scrollTop += button.getBoundingClientRect().top - top - 6;
      };
      button.addEventListener("click", toggle);
      if (expanded === t.id) reveal = toggle;
    }
    // Wait until later rows contribute their height before scrolling a search hit.
    if (reveal) reveal();
    else focus();
  }

  function render(node) {
    if (node.kind === "conversation") {
      const path = index.all.get(node.raw_id);
      if (path) reader(path);
      else body.append(el("p", { className: "et-note", text: "此时没有可显示的原话。" }));
      return true;
    }
    reset();
    if (node.kind === "event") navigation(node);
    return false;
  }

  function openEdge(edge) {
    const pair = index.byTurn.get(edge.dstNode.raw_id);
    if (pair && pair.path.id === edge.meta.conversation_key) open(pair.path, pair.i, true);
  }

  return { update, directory, render, reset, openEdge, count: () => index.all.size,
    connected: id => index.byTurn.has(id) };
}
