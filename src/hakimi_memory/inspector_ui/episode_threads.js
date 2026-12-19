/** Read the turns belonging to a single conversation without borrowing a mixed summary. */
import { badge, clear, el, formatTimestamp, isAbortError, truncateText } from "./utils.js";

const stamp = ts => formatTimestamp(ts).slice(5, 16);
const episodeNode = segment => "episode:" + segment.episode_id;

export function episodeIndex(paths, cutoff = null) {
  const all = new Map();
  const byEpisode = new Map();
  const spanning = [];
  for (const path of paths || []) {
    const segments = [];
    const episodes = new Set();
    let count = 0;
    let latest = -Infinity;
    let priorVisible = false;
    for (const segment of path.segments) {
      const turns = segment.turns.filter(t => cutoff === null || t.created_at <= cutoff);
      if (!turns.length) { priorVisible = false; continue; }
      const linked = priorVisible && segment.turns[0] === turns[0];
      const relation = linked || !segment.relation || segment.relation === "outside"
        ? segment.relation : "hidden";
      segments.push({ ...segment, relation, turns, offset: count });
      priorVisible = turns.at(-1) === segment.turns.at(-1);
      episodes.add(segment.episode_id);
      count += turns.length;
      for (const t of turns) latest = Math.max(latest, t.created_at);
    }
    if (!count) continue;
    const item = { ...path, segments, count, latest, episodes };
    all.set(path.id, item);
    for (const id of episodes) {
      if (!byEpisode.has(id)) byEpisode.set(id, []);
      byEpisode.get(id).push(item);
    }
    if (episodes.size > 1) spanning.push(item);
  }
  const recentFirst = (a, b) => b.latest - a.latest || b.count - a.count;
  spanning.sort(recentFirst);
  for (const items of byEpisode.values()) {
    items.sort((a, b) => b.episodes.size - a.episodes.size || recentFirst(a, b));
  }
  return { all, byEpisode, spanning };
}

export async function loadVerbatim(turn, target, options) {
  const { api, detailReq, select, current } = options;
  const req = detailReq.begin();
  target.textContent = "正在读取原话…";
  try {
    const event = await api.get("/api/explore/events/" + encodeURIComponent(turn.id), null,
      { signal: req.signal });
    if (req.isStale() || !target.isConnected || !current()) return;
    if (event.id !== turn.id || !event.dialogue) throw new Error();
    clear(target);
    for (const [role, label] of [["user", "你"], ["assistant", "助手"]]) {
      target.append(el("div", { className: "et-message et-" + role },
        el("strong", { text: label }),
        el("div", { className: "et-verbatim", text: event.dialogue[role] || "（空）" })));
    }
    target.append(el("button", { type: "button", className: "et-link", text: "定位原话节点 →",
      onClick: () => select("event:" + turn.id) }));
  } catch (err) {
    if (req.isStale() || !target.isConnected || !current() || isAbortError(err)) return;
    target.replaceChildren("读取失败 ", el("button", { type: "button", className: "et-link",
      text: "重试", onClick: () => loadVerbatim(turn, target, options) }));
  }
}

function legend() {
  return el("div", { className: "et-legend" },
    el("span", { text: "步骤可核对" }),
    el("span", { className: "is-shared", text: "同会话，顺序待确认" })
  );
}

export function createEpisodeController({ graph, select, api, detailReq, body, title, badges }) {
  let index = episodeIndex([]);
  let active = null;
  let anchor = null;
  let expanded = null;
  let edgeFilter = null;

  function update(paths, cutoff) {
    index = episodeIndex(paths, cutoff);
    if (!index.all.has(active)) reset();
    edgeFilter = null;
  }

  function reset() {
    active = anchor = expanded = edgeFilter = null;
    graph.setEpisodeFocus(null);
  }

  function snippet(turn) {
    return graph.nodeById.get("event:" + turn.id)?.text?.trim() || "";
  }

  function heading(path) {
    for (const s of path.segments) {
      for (const t of s.turns) {
        const text = snippet(t);
        if (text) return text;
      }
    }
    return path.source_badge + " · " + stamp(path.segments[0].turns[0].created_at);
  }

  function open(path, segment = path.segments[0], turn = null) {
    edgeFilter = null;
    active = path.id;
    anchor = segment.turns[0].id;
    expanded = turn?.id || null;
    select(episodeNode(segment));
    body.scrollTop = 0;
    const target = body.querySelector('.et-turn[aria-expanded="true"]') ||
      body.querySelector('.et-step[aria-current]');
    target?.focus({ preventScroll: true });
    if (turn && target) {
      body.scrollTop = Math.max(0, target.getBoundingClientRect().top -
        body.querySelector(".et-reader-head").getBoundingClientRect().bottom - 8);
    }
  }

  function openEdge(edge) {
    const ids = graph.visibleThreadIds(edge).filter(id => index.all.has(id));
    if (!ids.length) return;
    const selected = ids.includes(active) ? active : ids.length === 1 ? ids[0] : null;
    if (selected) {
      const path = index.all.get(selected);
      const segment = path.segments.find(s => episodeNode(s) === edge.target);
      if (segment) open(path, segment);
    } else {
      reset();
      edgeFilter = { node: edge.source, ids: new Set(ids) };
      select(edge.source);
      body.scrollTop = 0;
    }
  }

  function entry(path, onClick, segment, match) {
    const ordered = path.segments.slice(1).every(s => s.relation === "ordered");
    const local = segment ? path.segments.filter(s => s.episode_id === segment.episode_id)
      .reduce((n, s) => n + s.turns.length, 0) : 0;
    return el("button", {
      type: "button", className: "dialogue-entry et-entry", onClick,
      "aria-current": path.id === active ? "true" : null,
    },
      el("span", { className: "dialogue-entry-prompt", text: heading(path) }),
      match && snippet(match) !== heading(path)
        ? el("span", { className: "et-match", text: "↳ " + snippet(match) }) : null,
      el("span", { className: "dialogue-entry-info" },
        el("span", { className: "et-source", text: path.source_badge.replace(/[\[\]]/g, "") }),
        el("span", { className: "dialogue-entry-follow",
          text: `${path.episodes.size} 份归档 · ${path.count} 轮` }),
        el("span", { className: "et-sample" + (ordered ? "" : " is-shared"),
          hidden: path.episodes.size === 1, title: ordered ? "步骤可核对" : "存在顺序未确认的连接" }),
        el("time", { text: local ? `含 ${local} 轮` : stamp(path.latest) })
      )
    );
  }

  function directory(needle, list, count, close) {
    const rows = document.createDocumentFragment();
    let n = 0;
    for (const path of index.spanning) {
      let segment, match;
      if (needle) {
        for (const s of path.segments) {
          match = s.turns.find(t => [snippet(t), stamp(t.created_at), path.source_badge]
            .some(v => v.toLocaleLowerCase().includes(needle)));
          if (match) { segment = s; break; }
        }
        if (!match) continue;
      }
      rows.append(entry(path, () => { close(); open(path, segment, match); }, null, match));
      n++;
    }
    count.textContent = needle ? `${n} / ${index.spanning.length} 个会话` : `${n} 个跨归档会话`;
    list.replaceChildren(n ? rows : el("div", { className: "dialogue-empty", text: "没有匹配的会话" }));
    list.scrollTop = 0;
  }

  function menu(node, paths) {
    const section = el("section", { className: "ni-section et-menu" });
    const caption = edgeFilter ? "这条连线上的会话" : "当前归档中的会话";
    const head = el("div", { className: "et-head" },
      el("strong", { text: caption }),
      el("span", { text: `${paths.length} 个` })
    );
    if (edgeFilter) head.append(el("button", { type: "button", className: "et-link",
      text: "全部会话", onClick: () => { edgeFilter = null; select(node.id); } }));
    section.append(head);
    if (paths.some(p => p.episodes.size > 1)) section.append(legend());
    if (!paths.length) {
      section.append(el("p", { className: "et-note", text: "当前原话没有可核对的会话标识，保留原归档。" }));
    } else if (!edgeFilter && graph.asOfTs === null) {
      const known = paths.flatMap(path => path.segments)
        .reduce((n, s) => n + (s.episode_id === node.raw_id ? s.turns.length : 0), 0);
      const missing = (node.evidence_event_ids?.length || 0) - known;
      if (missing > 0) section.append(el("p", { className: "et-note",
        text: `另有 ${missing} 轮未能确定会话，仍可在下方查看原话。` }));
    }
    let shown = 0;
    const more = el("button", { type: "button", className: "et-link et-more" });
    function append(count) {
      for (const path of paths.slice(shown, shown + count)) {
        const segment = path.segments.find(s => s.episode_id === node.raw_id);
        section.append(entry(path, () => open(path, segment), segment));
        shown++;
      }
      if (shown < paths.length) {
        more.textContent = `再看 ${paths.length - shown} 个会话 ↓`;
        section.append(more);
      } else more.remove();
    }
    more.addEventListener("click", () => append(paths.length));
    append(3);
    body.append(section);
  }

  function reader(path, i) {
    const segment = path.segments[i];
    const turns = segment.turns;
    const route = el("div", { className: "et-route", role: "group", "aria-label": "切换会话分段" });
    for (const [j, s] of path.segments.entries()) {
      const when = stamp(s.turns[0].created_at);
      route.append(el("button", {
        type: "button", className: "et-step", "data-link": s.relation || "start",
        "aria-current": i === j ? "step" : null, "aria-label": `第 ${j+1} 段，${when}`,
        title: `${when} · ${s.turns.length} 轮`, onClick: () => open(path, s),
      }, el("span", { text: String(j + 1) })));
    }
    title.textContent = truncateText(heading(path), 40);
    badges.replaceChildren(badge("会话链", "badge-accent"), badge(path.source_badge),
      badge(`${path.episodes.size} 份归档 · ${path.count} 轮`));
    const back = el("button", { type: "button", className: "et-link", text: "‹ 归档详情",
      onClick: () => { reset(); select(episodeNode(segment)); body.scrollTop = 0; } });
    const go = (delta, label) => el("button", {
      type: "button", className: "et-link", text: label, disabled: !path.segments[i + delta],
      onClick: () => open(path, path.segments[i + delta]),
    });
    const head = el("div", { className: "et-reader-head" },
      el("div", { className: "et-head" }, back,
        el("span", { text: `第 ${i+1} / ${path.segments.length} 段` }),
        go(-1, "上一段"), go(1, "下一段")),
      route, path.segments.length > 1 ? legend() : null
    );
    const when = formatTimestamp(turns[0].created_at).slice(0, 10);
    const intro = el("div", { className: "et-intro" },
      el("strong", { text: when }),
      el("span", { text: `本段 ${turns.length} 轮 · ${path.order === "steps" ? "按原始步骤" : "按记录时间"}` })
    );
    body.append(head, intro);
    if (segment.relation === "outside") body.append(el("p", { className: "et-note",
      text: "之前有分段未载入，可在星图规模中选择「不限」。" }));
    const timeline = el("ol", { className: "et-timeline", "aria-label": "本段历史原话" });
    body.append(timeline);
    const reveal = (t, button, target) => {
      const old = timeline.querySelector('[aria-expanded="true"]');
      detailReq.cancel();
      if (old) {
        old.setAttribute("aria-expanded", "false");
        old.nextElementSibling.hidden = true;
        clear(old.nextElementSibling);
      }
      expanded = old === button ? null : t.id;
      if (expanded === null) return;
      button.setAttribute("aria-expanded", "true");
      target.hidden = false;
      loadVerbatim(t, target, { api, detailReq, select, current: () => expanded === t.id });
    };
    for (const [k, turn] of turns.entries()) {
      const target = el("div", { className: "et-raw", hidden: true });
      const button = el("button", {
        type: "button", className: "et-turn", "aria-expanded": "false",
        onClick: () => {
          reveal(turn, button, target);
          if (!target.hidden) body.scrollTop += button.getBoundingClientRect().top
            - head.getBoundingClientRect().bottom - 6;
        },
      },
        el("span", { className: "et-meta" },
          el("span", { text: `第 ${segment.offset + k + 1} 轮` }),
          el("time", { text: stamp(turn.created_at) }),
          turn.step != null ? el("span", { text: `步骤 ${turn.step}` }) : null
        ),
        el("span", { className: "et-preview", text: snippet(turn) || "读取这轮原话" })
      );
      timeline.append(el("li", null, button, target));
      if (expanded === turn.id) reveal(turn, button, target);
    }
    const current = route.querySelector('[aria-current]');
    route.scrollLeft = current.offsetLeft - (route.clientWidth - current.offsetWidth) / 2;
  }

  function render(node) {
    if (node.kind !== "episode") { reset(); return false; }
    if (edgeFilter?.node !== node.id) edgeFilter = null;
    let paths = index.byEpisode.get(node.raw_id) || [];
    if (edgeFilter) paths = paths.filter(p => edgeFilter.ids.has(p.id));
    const selected = paths.find(p => p.id === active);
    const focused = selected ? [selected] : paths;
    const numbers = new Map();
    if (selected) {
      selected.segments.forEach((s, i) => {
        const id = episodeNode(s);
        numbers.set(id, numbers.has(id) ? numbers.get(id) + "·" + (i + 1) : String(i + 1));
      });
    }
    graph.setEpisodeFocus(selected || focused.some(p => p.episodes.size > 1) ? {
      ids: new Set(focused.map(p => p.id)),
      nodes: new Set(focused.flatMap(p => p.segments.map(episodeNode))),
      numbers,
      exclusive: Boolean(selected || edgeFilter),
    } : null);
    if (!selected) {
      active = anchor = expanded = null;
      menu(node, paths);
      return false;
    }
    let i = selected.segments.findIndex(s => s.episode_id === node.raw_id &&
      s.turns.some(t => t.id === anchor));
    if (i < 0) {
      i = selected.segments.findIndex(s => s.episode_id === node.raw_id);
      anchor = selected.segments[i].turns[0].id;
      expanded = null;
    }
    reader(selected, i);
    return true;
  }

  return { update, render, directory, openEdge, reset, count: () => index.spanning.length };
}
