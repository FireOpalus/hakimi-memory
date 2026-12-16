/** Verified AGY task paths. Keep the force layout and its pinned positions intact. */
import { clear, el, formatTimestamp } from "./utils.js";

export function dialogueIndex(turns, asOf) {
  const visible = new Map();
  const previous = new Map();
  const next = new Map();
  for (const turn of turns) {
    if (asOf === null || turn.created_at <= asOf) visible.set(turn.id, turn);
  }
  for (const turn of visible.values()) {
    const parent = visible.get(turn.previous_id);
    if (!parent || parent.source !== turn.source || parent.created_at > turn.created_at) continue;
    previous.set(turn.id, parent);
    next.set(parent.id, turn);
  }
  const links = [...previous.keys()].map(id => visible.get(id))
    .sort((a, b) => b.created_at - a.created_at);
  const connected = id => previous.has(id) || next.has(id);

  function path(id) {
    if (!connected(id)) return [];
    const chain = [visible.get(id)];
    const seen = new Set([id]);
    for (let p = previous.get(id); p && !seen.has(p.id); p = previous.get(p.id)) {
      seen.add(p.id);
      chain.push(p);
    }
    chain.reverse();
    for (let n = next.get(id); n && !seen.has(n.id); n = next.get(n.id)) {
      seen.add(n.id);
      chain.push(n);
    }
    return chain;
  }

  return { links, previous, connected, path };
}

export function createDialogueController({ select, hideSearch, inspector, body, onLayoutChange, episodes, conversations }) {
  const toggle = document.getElementById("dialogue-toggle");
  const browser = document.getElementById("dialogue-browser");
  const filter = document.getElementById("dialogue-filter");
  const count = document.getElementById("dialogue-count");
  const list = document.getElementById("dialogue-list");
  const modes = document.getElementById("dialogue-modes");
  const archiveMode = document.getElementById("episode-mode");
  const followupMode = document.getElementById("followup-mode");
  const conversationMode = document.getElementById("conversation-mode");
  const buttons = [conversationMode, archiveMode, followupMode];
  let selectedMode = conversationMode;
  const stage = document.getElementById("dialogue-stage");
  const map = el("section", { className: "dialogue-map", "aria-label": "当前对话链" });
  const opener = el("button", {
    type: "button", className: "dialogue-reopen", text: "展开对话链",
    onClick: () => {
      collapsed = false;
      place();
      onLayoutChange();
      map.querySelector('[aria-current="step"]')?.focus({ preventScroll: true });
    },
  });
  let index = dialogueIndex([], null);
  let selected = null;
  let inline = false;
  let collapsed = false;

  function closeBrowser(returnFocus = false) {
    if (browser.hidden) return false;
    browser.hidden = true;
    toggle.setAttribute("aria-expanded", "false");
    filter.value = "";
    clear(list);
    if (returnFocus) toggle.focus({ preventScroll: true });
    return true;
  }

  async function choose(turn) {
    closeBrowser();
    collapsed = false;
    await select("event:" + turn.id);
    if (selected === turn.id) {
      map.querySelector('[aria-current="step"]')?.focus({ preventScroll: true });
    }
  }

  function renderList() {
    const needle = filter.value.trim().toLocaleLowerCase();
    conversationMode.hidden = !conversations.count();
    archiveMode.hidden = !episodes.count();
    followupMode.hidden = !index.links.length;
    const available = buttons.filter(b => !b.hidden);
    modes.hidden = available.length < 2;
    const current = selectedMode.hidden ? available[0] : selectedMode;
    for (const button of buttons) button.setAttribute("aria-pressed", String(button === current));
    filter.placeholder = current === followupMode ? "按原始问题或跟进内容筛选" : "按原话预览、日期或来源筛选";
    if (current === conversationMode) return conversations.directory(needle, list, count, closeBrowser);
    if (current === archiveMode) return episodes.directory(needle, list, count, closeBrowser);
    const items = [];
    for (const turn of index.links) {
      const parent = index.previous.get(turn.id);
      const root = index.path(turn.id)[0];
      if ([root.user, parent.user, turn.user, turn.proposal, turn.assistant]
        .some(text => (text || "").toLocaleLowerCase().includes(needle))) {
        items.push({ turn, root, parent });
      }
    }
    count.textContent = needle ? `${items.length} / ${index.links.length} 条跟进` : `${items.length} 条跟进`;
    clear(list);
    if (!items.length) {
      list.appendChild(el("div", { className: "dialogue-empty", text: "没有匹配的对话" }));
      return;
    }
    const fragment = document.createDocumentFragment();
    for (const { turn, root, parent } of items) {
      const origin = turn.archived ? "前次存档" : "对话前文";
      const follow = root === parent ? turn.user : parent.user + " → " + turn.user;
      fragment.appendChild(el("button", {
        type: "button", className: "dialogue-entry", onClick: () => choose(turn),
        "aria-current": selected === turn.id ? "true" : null,
      },
        el("span", { className: "dialogue-entry-prompt", text: root.user }),
        el("span", { className: "dialogue-entry-info" },
          el("span", { className: "dialogue-entry-follow", text: "↳ " + follow }),
          el("span", { className: turn.archived ? "is-archive" : "", text: origin }),
          el("time", { text: formatTimestamp(turn.created_at).slice(5, 16) })
        )
      ));
    }
    list.appendChild(fragment);
    list.scrollTop = 0;
  }

  function openBrowser() {
    hideSearch();
    toggle.setAttribute("aria-expanded", "true");
    browser.hidden = false;
    filter.value = "";
    renderList();
    filter.focus({ preventScroll: true });
  }
  toggle.addEventListener("click", () => {
    if (!closeBrowser()) openBrowser();
  });
  for (const mode of buttons) {
    mode.addEventListener("click", () => {
      selectedMode = mode;
      filter.value = "";
      renderList();
    });
  }
  filter.addEventListener("input", renderList);
  filter.addEventListener("keydown", ev => {
    if (ev.isComposing || ev.key !== "Enter") return;
    // Choosing a single match moves focus. Do not click the newly focused
    // turn or step a second time with the same key press.
    ev.preventDefault();
    const matches = list.querySelectorAll(".dialogue-entry");
    if (matches.length === 1) matches[0].click();
    else matches[0]?.focus();
  });
  document.getElementById("dialogue-browser-close").addEventListener("click", () => closeBrowser(true));
  document.addEventListener("pointerdown", ev => {
    if (!browser.contains(ev.target) && !toggle.contains(ev.target)) closeBrowser();
  });
  document.addEventListener("focusin", ev => {
    if (!browser.contains(ev.target) && !toggle.contains(ev.target)) closeBrowser();
  });

  function update(turns, asOf) {
    index = dialogueIndex(turns || [], asOf);
    toggle.hidden = !index.links.length && !episodes.count() && !conversations.count();
    if (toggle.hidden) closeBrowser();
    if (!browser.hidden) renderList();
  }

  function place() {
    const opened = Boolean(selected) && !collapsed;
    inspector.classList.toggle("has-dialogue", opened && inline);
    stage.hidden = !opened || inline;
    if (!opened) {
      map.remove();
      if (selected) body.prepend(opener);
      else opener.remove();
      return;
    }
    opener.remove();
    const host = inline ? body : stage;
    if (map.parentNode !== host) host.prepend(map);
    const path = map.querySelector(".dialogue-path");
    const active = path?.querySelector('[aria-current="step"]')?.closest("li");
    if (active && path.scrollHeight > path.clientHeight) {
      path.scrollTop = active.offsetTop - (path.clientHeight - active.offsetHeight) / 2;
    }
  }

  function layout({ left, right, top, bottom }) {
    const available = window.innerWidth - left - right;
    const width = Math.min(408, Math.round(available * 0.44));
    // Leave the layers toggle reachable when the left rail is collapsed.
    const start = top + (left <= 16 ? 58 : 14);
    inline = available < 730 || window.innerHeight - start - bottom < 300;
    stage.style.left = (left + 8) + "px";
    stage.style.width = width + "px";
    stage.style.top = start + "px";
    stage.style.bottom = (bottom + 4) + "px";
    if (selected) place();
    return stage.hidden ? left : left + width + 20;
  }

  function renderSelection(id) {
    const turns = index.path(id);
    const moveFocus = map.contains(document.activeElement) || browser.contains(document.activeElement);
    if (id !== selected) collapsed = false;
    selected = turns.length ? id : null;
    clear(map);
    if (!selected) {
      place();
      return;
    }
    const archived = turns.some(t => t.archived);
    const headline = el("div", { className: "dialogue-map-head" },
      el("strong", { text: "对话链" }),
      el("span", { text: `${turns.length} 轮` }),
      el("span", { className: "dialogue-map-date", text: formatTimestamp(turns[0].created_at).slice(0, 10) }),
      el("button", {
        type: "button", className: "dialogue-shrink", text: "收起",
        onClick: () => {
          collapsed = true;
          place();
          onLayoutChange();
          opener.focus({ preventScroll: true });
        },
      })
    );
    const path = el("ol", { className: "dialogue-path" });
    turns.forEach((turn, i) => {
      const current = turn.id === selected;
      const later = turns[i + 1];
      const title = i === 0 ? "起始任务" : "后续跟进";
      const summary = later?.proposal || turn.assistant;
      const date = formatTimestamp(turn.created_at);
      const sameDate = date.slice(0, 10) === formatTimestamp(turns[0].created_at).slice(0, 10);
      const row = el("button", {
        type: "button", className: "dialogue-stop",
        "aria-current": current ? "step" : null,
        onClick: () => { if (!current) choose(turn); },
      },
        el("span", { className: "dialogue-star", "aria-hidden": "true" }),
        el("span", { className: "dialogue-stop-meta" },
          el("span", { text: title }),
          el("time", { text: sameDate ? date.slice(11, 19) : date.slice(5, 16) }),
          current ? el("span", { className: "dialogue-current-tag", text: "当前" }) : null
        ),
        el("span", { className: "dialogue-question", text: turn.user }),
        el("span", { className: "dialogue-summary", text: summary })
      );
      path.appendChild(el("li", { className: turn.archived ? "is-archive" : "" }, row));
    });
    map.append(headline, path);
    if (archived) {
      map.appendChild(el("div", { className: "dialogue-origin" },
        el("span", { "aria-hidden": "true" }),
        "虚线连接同会话前次存档，中间可能缺少对话"
      ));
    }
    place();
    if (moveFocus) map.querySelector('[aria-current="step"]')?.focus({ preventScroll: true });
  }

  function reset() {
    selectedMode = conversationMode;
    closeBrowser();
    filter.value = "";
    clear(list);
    update([], null);
    renderSelection(null);
  }
  return { update, layout, renderSelection, closeBrowser, reset, connected: id => index.connected(id) };
}
