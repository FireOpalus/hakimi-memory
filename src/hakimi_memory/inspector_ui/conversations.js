/** Private raw turn paths. The index contains only turns visible at the current time. */
import { badge, clear, el, formatTimestamp, truncateText } from "./utils.js";
import { loadVerbatim } from "./episode_threads.js";

const stamp = ts => formatTimestamp(ts).slice(5, 16);
const eventNode = id => "event:" + id;
const hub = id => "conversation:" + id;
const PAGE = 16;

export function conversationIndex(paths, cutoff = null) {
  const all = new Map(), byTurn = new Map();
  let turnCount = 0;
  for (const path of paths || []) {
    const turns = [];
    let previous = false, latest = -Infinity;
    for (const t of path.turns) {
      const earlier = (t.earlier_replies || []).filter(r => cutoff === null || r.created_at <= cutoff);
      const visible = cutoff === null || t.created_at <= cutoff;
      const current = visible ? t : earlier.pop();
      if (!current) { previous = false; continue; }
      const partial = !visible || Boolean(t.partial);
      turns.push({ id: current.id, created_at: current.created_at, step: t.step, partial,
        segment_start: t.segment_start, archive_only: Boolean(t.archive_only),
        earlier_replies: earlier, linked: !partial && previous && t.linked });
      latest = Math.max(latest, current.created_at);
      previous = !partial;
    }
    if (!turns.length) continue;
    const item = { ...path, turns, latest };
    all.set(path.id, item);
    turnCount += turns.length;
    turns.forEach((t, i) => {
      const position = { path: item, i };
      byTurn.set(t.id, position);
      for (const reply of t.earlier_replies) byTurn.set(reply.id, position);
    });
  }
  const sorted = [...all.values()].sort((a, b) => b.latest - a.latest || b.turns.length - a.turns.length);
  return { all, byTurn, sorted, turnCount };
}

export function createConversationController({ graph, select, api, detailReq, body, title, badges }) {
  let index = conversationIndex([]);
  let anchor = null, expanded = null, whole = false;
  const snippet = t => graph.nodeById.get(eventNode(t.id))?.text?.trim() || "";
  const heading = path => snippet(path.turns[0]) || path.source_badge + " · " + stamp(path.turns[0].created_at);

  function reset() {
    if (expanded && graph.episodeFocus?.raw) detailReq.cancel();
    anchor = expanded = null;
    whole = false;
    if (graph.episodeFocus?.raw) graph.setEpisodeFocus(null);
  }

  function update(paths, cutoff) {
    index = conversationIndex(paths, cutoff);
    if (expanded && index.byTurn.has(expanded)) {
      const { path, i } = index.byTurn.get(expanded);
      anchor = path.turns[i].id;
    } else if (!index.byTurn.has(anchor)) {
      reset();
    } else if (expanded) {
      if (graph.episodeFocus?.raw) detailReq.cancel();
      expanded = null;
    }
  }

  function open(path, i = 0, expand = false, replyId = null) {
    if (index.byTurn.get(anchor)?.path !== path) whole = false;
    anchor = path.turns[i].id;
    expanded = expand ? replyId || anchor : null;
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
    count.textContent = needle ? `${n} / ${index.all.size} 个会话` : `${n} 个会话 · ${index.turnCount} 轮`;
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
    if (!found) {
      if (!node.meta?.conversation_key) {
        body.append(el("p", { className: "et-note",
          text: "这条原话还没有可核实的会话归属，仍可单独检索和引用。" }));
      }
      return;
    }
    const { path, i } = found;
    const { turns } = path;
    const bar = el("div", { className: "ct-nav" },
      el("div", { className: "et-head" },
        nav(`查看会话 · ${i+1}/${turns.length}`, true, () => open(path, i, true, node.raw_id), "ct-open"),
        nav(turns[i].archive_only ? "前次存档" : "上一轮", turns[i].linked,
          () => select(eventNode(turns[i-1].id)), "ct-prev"),
        nav(turns[i].archive_only ? "后续存档" : "下一轮", turns[i+1]?.linked,
          () => select(eventNode(turns[i+1].id)), "ct-next")
      )
    );
    if (turns[i].id !== node.raw_id) {
      bar.append(nav("同一轮的较早回复 · 查看最新回复", true,
        () => select(eventNode(turns[i].id)), "ct-latest"));
    }
    if ((i && !turns[i].linked) || (turns[i+1] && !turns[i+1].linked)) {
      bar.append(el("p", { className: "et-note", text: "这里的前后关系不确定，可在会话中分段查看。" }));
    }
    body.append(bar);
  }

  function reader(path) {
    const turns = path.turns;
    const pos = index.byTurn.get(anchor);
    if (pos?.path !== path) whole = false;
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
    if (turns.length > PAGE) reader.append(head);
    if (graph.truncatedEvents) {
      reader.append(el("p", { className: "et-note", text: "这里只显示已加载的原话。将星图规模设为「不限」可查看全部。" }));
    }
    if (turns.slice(start, end).some(t => t.archive_only)) {
      reader.append(el("p", { className: "et-note",
        text: "这页含旧存档，按已保存的用户步骤排列，中间可能有未保存的对话。" }));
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
        if (turns[k].earlier_replies.some(reply => reply.id === expanded)) {
          nodes.add(eventNode(expanded));
        }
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
        const reason = t.segment_start ? "同会话的独立片段" : "前后关系未确认";
        row.append(el("div", { className: "ct-date",
          text: [day !== date ? date : "", split ? reason : ""].filter(Boolean).join(" · ") }));
        day = date;
      }
      const target = el("div", { id: `ct-reply-${k}`, className: "et-raw", hidden: true });
      const button = el("button", {
        type: "button", className: "et-turn", "aria-expanded": "false", "aria-controls": target.id,
      },
        el("span", { className: "et-meta" },
          el("span", { text: `第 ${k+1} 轮` }),
          el("time", { text: formatTimestamp(t.created_at).slice(11, 16) }),
          t.step != null ? el("span", { className: "ct-step", text: `步骤 ${t.step}` }) : null,
          t.earlier_replies.length ? el("span", { className: "ct-replies",
            text: `${t.earlier_replies.length + 1} 条回复` }) : null
        ),
        el("span", { className: "et-preview", text: snippet(t) || "读取这轮原话" })
      );
      row.append(button, target);
      timeline.append(row);
      const toggle = (replyId = t.id) => {
        detailReq.cancel();
        const old = timeline.querySelector('[aria-expanded="true"]');
        if (old) {
          old.setAttribute("aria-expanded", "false");
          old.removeAttribute("aria-current");
          old.nextElementSibling.hidden = true;
          clear(old.nextElementSibling);
        }
        anchor = t.id;
        expanded = old === button ? null : replyId;
        focus();
        if (expanded === null) return;
        button.setAttribute("aria-expanded", "true");
        button.setAttribute("aria-current", "step");
        target.hidden = false;
        const content = el("div", { className: "ct-content" });
        const show = reply => {
          expanded = reply.id;
          focus();
          loadVerbatim(reply, content, { api, detailReq, select, current: () => expanded === reply.id });
        };
        const options = [t, ...t.earlier_replies.slice().reverse()];
        if (options.length > 1) {
          const picker = el("select", { className: "ct-picker", "aria-label": `第 ${k+1} 轮的回复` },
            ...options.map((reply, j) => el("option", {
              value: String(j), selected: reply.id === replyId,
              text: j ? `回复 ${options.length - j} · ${formatTimestamp(reply.created_at).slice(5, 16)}${reply.reply_step == null ? "" : ` · 步骤 ${reply.reply_step}`}` :
                (t.partial ? "当前可见回复" : "最新回复"),
            }))
          );
          picker.addEventListener("change", () => show(options[picker.selectedIndex]));
          target.append(picker);
        }
        target.append(content);
        show(options.find(r => r.id === replyId) || t);
        const top = Math.max(body.getBoundingClientRect().top, head.isConnected ? head.getBoundingClientRect().bottom : 0);
        body.scrollTop += button.getBoundingClientRect().top - top - 6;
      };
      button.addEventListener("click", () => toggle());
      if (expanded && index.byTurn.get(expanded)?.i === k) reveal = () => toggle(expanded);
    }
    // Wait until later rows contribute their height before scrolling a search hit.
    if (reveal) reveal();
    else focus();
  }

  function render(node) {
    if (node.kind === "conversation") {
      const path = index.all.get(node.raw_id);
      if (path) reader(path);
      else {
        reset();
        body.append(el("p", { className: "et-note", text: "此时没有可显示的原话。" }));
      }
      return true;
    }
    reset();
    if (node.kind === "event") navigation(node);
    return false;
  }

  function openEdge(edge) {
    const pair = index.byTurn.get(edge.dstNode.raw_id);
    if (pair && pair.path.id === edge.meta.conversation_key) open(pair.path, pair.i, true, edge.dstNode.raw_id);
  }

  return { update, directory, render, reset, openEdge, count: () => index.all.size,
    connected: id => index.byTurn.has(id) };
}
