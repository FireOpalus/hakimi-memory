/** Private raw turn paths. The index contains only turns visible at the current time. */
import { badge, clear, el, formatTimestamp, truncateText } from "./utils.js";
import { loadVerbatim } from "./episode_threads.js";

const stamp = ts => formatTimestamp(ts).slice(5, 16);
const eventNode = id => "event:" + id;
const hub = id => "conversation:" + id;
const PAGE = 16;

const CONVO_DATE_PREFIX_RE = /^(?:20\d{2}\s*[年/-]\s*\d{1,2}\s*[月/-]\s*\d{1,2}\s*日?|\d{1,2}月\d{1,2}日)[，,：:\s]*/;
const CONVO_BOILERPLATE_PREFIX_RE = /^(?:(?:经|应|由|针对)?用户(?:明确|主动|确认|要求|决定|提出|同意|表示|反映|核查)?[，,：:\s]*|已完成\s*|已确认\s*)/;
const CONVO_SLASH_CMD_RE = /^(?:(?:\/(?:swarm|notes|plan|browser|compact|goal|grill-me|boost|teamwork|learn|schedule)\b|@Notes\b)\s*)+/i;
const CONVO_OPENING_FILLER_RE = /^(?:\d+\s*[.)、]\s*)?(?:(?:可以[啊呀吧]?|好的|行|嗯)[，,\s]+)?(?:请问|麻烦|帮我看看|帮我查一下|帮我查下|帮我|帮忙|你觉得|那你觉得|你说我们|你说|那我们现在有哪些|顺便把|顺便|可以把|可以帮我|如何评价|为什么会有|为什么|我才看到有|我刚看到|那就给|那就)\s*/;
const CONVO_TRAILING_MODAL_RE = /(?:会不会效果更好|有必要存到记忆系统里吗|要不要也存到记忆里|有没有必要|怎么样|行不行|好不好|可以吗|吗喵|呀喵|吧喵|喵|呗|呢|吗|吧|呀|啦|啊)[？?！!）)\s~～]*$/;
const CONVO_LOW_SIGNAL_RE = /^(?:继续|继续吧|好|好的|可以|行|收到|明白|推送|推送一下|推送上线|可以[，,]?推送上线|上线到正式版本|先试试|先试试看|先测一下|先代理看一眼|前者|后者|1\s*2\s*都是|早呀|早安|晚安|在吗|干嘛呢|怎么了|没事|谢谢|辛苦了|ok|yes|no|continue)$/i;
const CONVO_TECH_TOKEN_RE = /[A-Za-z][A-Za-z0-9._-]{2,}/;
const CONVO_CLAUSE_BREAK_RE = /[，,；;。：:]|(?:\s*(?:且|并|以及)\s*)/g;
const CONVO_CORE_ENTITIES = new Set(["boiser", "哈基米", "hakimi", "geminy", "owner", "主人", "助手"]);
const CONVO_GENERIC_TAGS = new Set(["", "dialogue", "日常交流", "general", "chat", "default"]);

function trimUnmatchedParens(str) {
  let s = str;
  const countCh = (txt, ch) => {
    let n = 0;
    for (let i = 0; i < txt.length; i++) if (txt[i] === ch) n++;
    return n;
  };
  while (s.endsWith(")") || s.endsWith("）")) {
    if (s.endsWith(")") && countCh(s, "(") < countCh(s, ")")) {
      s = s.slice(0, -1).trimEnd();
    } else if (s.endsWith("）") && countCh(s, "（") < countCh(s, "）")) {
      s = s.slice(0, -1).trimEnd();
    } else {
      break;
    }
  }
  for (const [opener, closer] of [["(", ")"], ["（", "）"]]) {
    if (countCh(s, opener) > countCh(s, closer)) {
      const idx = s.lastIndexOf(opener);
      if (idx >= 6) s = s.slice(0, idx).replace(/[。；，,;：:、\s]+$/, "");
    }
  }
  return s;
}

function condenseSessionTitle(raw, maxLen = 22) {
  let s = String(raw ?? "").replace(/\s+/g, " ").trim();
  if (!s) return "";
  s = s.replace(CONVO_DATE_PREFIX_RE, "").trim();
  s = s.replace(CONVO_BOILERPLATE_PREFIX_RE, "").trim();
  s = s.replace(/[。；，,;：:？?！!~～\s]+$/, "");
  s = trimUnmatchedParens(s);
  if (!s || s.length <= maxLen) return s;
  let bestCut = -1;
  CONVO_CLAUSE_BREAK_RE.lastIndex = 0;
  let m;
  while ((m = CONVO_CLAUSE_BREAK_RE.exec(s)) !== null) {
    if (m.index >= 8 && m.index <= maxLen) bestCut = m.index;
    else if (m.index > maxLen) break;
  }
  if (bestCut >= 8) {
    return trimUnmatchedParens(s.slice(0, bestCut).replace(/[。；，,;：:、\s]+$/, ""));
  }
  let cut = maxLen - 1;
  if (cut < s.length && /[A-Za-z0-9]/.test(s[cut - 1]) && /[A-Za-z0-9]/.test(s[cut])) {
    const minSp = Math.max(8, cut - 7);
    const sp = s.lastIndexOf(" ", cut);
    if (sp >= minSp) cut = sp;
  }
  const trimmed = trimUnmatchedParens(s.slice(0, cut).replace(/[。；，,;：:、\s]+$/, ""));
  return (trimmed || s.slice(0, cut)) + "…";
}

function extractTurnUserText(evNode) {
  if (!evNode) return "";
  const text = String(evNode.text || "").trim();
  if (text) return text;
  const preview = String(evNode.preview || "").trim();
  if (preview) {
    const firstLine = preview.split(/\r?\n/)[0].trim();
    for (const prefix of ["BOISER:", "BOISER：", "用户:", "用户："]) {
      if (firstLine.startsWith(prefix)) return firstLine.slice(prefix.length).trim();
    }
    return firstLine;
  }
  return String(evNode.label || "").trim();
}

function cleanTurnHeadline(raw) {
  const lines = String(raw || "").split(/\r?\n/).map(ln => ln.trim()).filter(Boolean);
  if (!lines.length) return { phrase: "", score: 0 };
  let head = lines[0];
  if (lines.length > 1 && CONVO_SLASH_CMD_RE.test(head + " ") && !head.replace(CONVO_SLASH_CMD_RE, "").trim()) {
    head = head + " " + lines[1];
  }
  let s = head.replace(/\s+/g, " ").trim();
  s = s.replace(CONVO_SLASH_CMD_RE, "").trim();
  s = s.replace(CONVO_OPENING_FILLER_RE, "").trim();
  s = s.replace(CONVO_TRAILING_MODAL_RE, "").trim();
  s = s.replace(/^[？?！!。，,；;：:[\]~～\s]+|[？?！!。，,；;：:[\]~～\s]+$/g, "");
  s = trimUnmatchedParens(s);
  if (!s) return { phrase: "", score: 0 };
  if (CONVO_LOW_SIGNAL_RE.test(s) || s.length <= 2) {
    return { phrase: condenseSessionTitle(s, 22), score: 0.2 };
  }
  let score = Math.min(24, s.length);
  if (CONVO_TECH_TOKEN_RE.test(s)) score += 8;
  if (s.length >= 8 && s.length <= 28) score += 4;
  return { phrase: condenseSessionTitle(s, 22), score };
}

function buildEventToFactsMap(graph, cutoff = null) {
  const map = new Map();
  if (!graph?.nodeById) return map;
  const push = (evId, factNode) => {
    if (!evId || !factNode || factNode.kind !== "fact") return;
    if (cutoff !== null) {
      const born = Number(factNode.valid_from ?? factNode.created_at ?? 0);
      if (born > cutoff) return;
    }
    let arr = map.get(evId);
    if (!arr) { arr = []; map.set(evId, arr); }
    if (!arr.includes(factNode)) arr.push(factNode);
  };
  for (const e of graph.edges || []) {
    if (e.kind !== "evidence") continue;
    const srcId = typeof e.source === "string" ? e.source : e.srcNode?.id || e.source?.id;
    const dstId = typeof e.target === "string" ? e.target : e.dstNode?.id || e.target?.id;
    const src = e.srcNode || graph.nodeById.get(srcId);
    const dst = e.dstNode || graph.nodeById.get(dstId);
    if (src?.kind === "fact" && dst?.kind === "event") {
      push(dst.raw_id || String(dst.id || "").replace(/^event:/, ""), src);
    } else if (dst?.kind === "fact" && src?.kind === "event") {
      push(src.raw_id || String(src.id || "").replace(/^event:/, ""), dst);
    }
  }
  for (const node of graph.nodeById.values()) {
    if (node?.kind !== "fact" || !Array.isArray(node.evidence_event_ids)) continue;
    for (const eid of node.evidence_event_ids) push(String(eid || ""), node);
  }
  return map;
}

export function synthesizeConversationTitle(path, graph, cutoff = null, _eventToFacts = null) {
  const turns = Array.isArray(path?.turns)
    ? (cutoff === null ? path.turns : path.turns.filter(t => Number(t.created_at ?? 0) <= cutoff))
    : [];
  const firstNode = turns.length ? graph?.nodeById?.get(eventNode(turns[0].id)) : null;
  const rawFirst = String(firstNode?.label || extractTurnUserText(firstNode) || "").trim();

  if (cutoff === null && typeof path?.title === "string") {
    const provided = path.title.trim();
    if (provided && provided !== rawFirst) return provided;
  }
  if (!turns.length) {
    return (typeof path?.title === "string" && path.title.trim()) || path?.source_badge || "原话会话";
  }

  // Strategy A: Condense highest-signal visible fact cited from this conversation.
  const evToFacts = _eventToFacts || buildEventToFactsMap(graph, cutoff);
  const seenFids = new Set();
  const citedFacts = [];
  for (const m of turns) {
    for (const t of [m, ...(m.earlier_replies || [])]) {
      for (const factNode of evToFacts.get(String(t.id || "")) || []) {
        if (factNode?.id && !seenFids.has(factNode.id)) {
          seenFids.add(factNode.id);
          citedFacts.push(factNode);
        }
      }
    }
  }
  const nonRecap = citedFacts.filter(f => String(f.category || "") !== "turn_recap");
  const factPool = nonRecap.length ? nonRecap : citedFacts;
  if (factPool.length) {
    const catRank = { milestone: 4, decision: 3, preference: 2, fact: 2, event: 1 };
    const isActiveFact = f => {
      if (cutoff !== null) {
        const until = f.valid_until != null ? Number(f.valid_until) : null;
        return until === null || until > cutoff;
      }
      return f.is_active !== false && !f.superseded_by;
    };
    factPool.sort((a, b) =>
      (Number(isActiveFact(b)) - Number(isActiveFact(a))) ||
      ((catRank[a.category] || 1) < (catRank[b.category] || 1) ? 1 : (catRank[a.category] || 1) > (catRank[b.category] || 1) ? -1 : 0) ||
      (Number(b.heat || 1) - Number(a.heat || 1)) ||
      (Number(a.created_at || 0) - Number(b.created_at || 0))
    );
    const primary = condenseSessionTitle(factPool[0].label || "", 22);
    if (primary) {
      if (primary.length <= 11) {
        const entCounts = new Map();
        for (const f of factPool) {
          for (const rawEnt of f.entities || []) {
            const ent = String(rawEnt || "").trim().replace(/^@+/, "");
            const low = ent.toLowerCase();
            if (ent && !CONVO_CORE_ENTITIES.has(low) && ent.length <= 16) {
              entCounts.set(ent, (entCounts.get(ent) || 0) + 1);
            }
          }
        }
        const topEnt = [...entCounts.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))[0]?.[0];
        if (topEnt && !primary.toLowerCase().includes(topEnt.toLowerCase())) {
          const combined = `${topEnt}：${primary}`;
          if (combined.length <= 22) return combined;
        }
      }
      return primary;
    }
  }

  // Strategy B: Multi-turn substantive prompt condensation (skips /swarm & bare confirmations).
  let bestPhrase = "";
  let bestScore = -1;
  const domainTags = new Map();
  for (let i = 0; i < turns.length; i++) {
    const evNode = graph?.nodeById?.get(eventNode(turns[i].id));
    if (!evNode) continue;
    for (const tg of evNode.tags || []) {
      const cleanTg = String(tg || "").trim().replace(/^#+/, "");
      const low = cleanTg.toLowerCase();
      if (cleanTg && !CONVO_GENERIC_TAGS.has(low) && cleanTg.length <= 18) {
        domainTags.set(cleanTg, (domainTags.get(cleanTg) || 0) + 1);
      }
    }
    const { phrase, score } = cleanTurnHeadline(extractTurnUserText(evNode));
    const ranked = score - i * 0.05;
    if (phrase && ranked > bestScore) {
      bestScore = ranked;
      bestPhrase = phrase;
    }
  }
  if (bestPhrase && bestScore >= 4) {
    if (bestPhrase.length <= 10 && domainTags.size) {
      const topTag = [...domainTags.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))[0]?.[0];
      if (topTag && !bestPhrase.toLowerCase().includes(topTag.toLowerCase())) {
        const combined = `${topTag}：${bestPhrase}`;
        if (combined.length <= 22) return combined;
      }
    }
    return bestPhrase;
  }
  if (bestPhrase) return bestPhrase;
  return condenseSessionTitle(rawFirst, 22) || rawFirst || (path.source_badge + " · " + stamp(turns[0].created_at));
}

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
  let currentCutoff = null;
  let anchor = null, expanded = null, whole = false;
  const snippet = t => graph.nodeById.get(eventNode(t.id))?.text?.trim() || "";
  const heading = path => path.synthesizedTitle || synthesizeConversationTitle(path, graph, currentCutoff) || snippet(path.turns[0]) || path.source_badge + " · " + stamp(path.turns[0].created_at);

  function reset() {
    if (expanded && graph.episodeFocus?.raw) detailReq.cancel();
    anchor = expanded = null;
    whole = false;
    if (graph.episodeFocus?.raw) graph.setEpisodeFocus(null);
  }

  function update(paths, cutoff) {
    currentCutoff = cutoff ?? null;
    index = conversationIndex(paths, cutoff);
    const evToFacts = buildEventToFactsMap(graph, currentCutoff);
    let labelsChanged = false;
    for (const item of index.sorted) {
      const nextTitle = synthesizeConversationTitle(item, graph, currentCutoff, evToFacts);
      item.synthesizedTitle = nextTitle;
      const hubNode = graph?.nodeById?.get(hub(item.id));
      if (hubNode) {
        if (hubNode._rawRootLabel === undefined) hubNode._rawRootLabel = hubNode.label;
        if (nextTitle && hubNode.label !== nextTitle) {
          hubNode.label = nextTitle;
          labelsChanged = true;
        }
        const nextSub = `${item.source_badge} · ${item.turns.length} 轮会话`;
        if (hubNode.subtitle !== nextSub) hubNode.subtitle = nextSub;
      }
    }
    if (labelsChanged) graph?._requestRender?.();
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
      const label = heading(path);
      let found = needle ? path.turns.findIndex(t =>
        [graph.nodeById.get(eventNode(t.id))?.preview, stamp(t.created_at), path.source_badge]
          .some(v => v?.toLocaleLowerCase().includes(needle))) : 0;
      if (found < 0 && needle && label.toLocaleLowerCase().includes(needle)) found = 0;
      if (found < 0) continue;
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
