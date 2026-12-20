/**
 * Hakimi Memory Inspector — Memory Explorer & Global Evidence Slide-Over Drawer
 */

import {
  EPISODES,
  el,
  clear,
  badge,
  createFocusTrap,
  createLatestRequest,
  evidenceChip,
  factTemporalStatus,
  formatBytes,
  formatInt,
  formatPct,
  formatRelativeTime,
  formatTimestamp,
  isAbortError,
  renderSafeMarkdown,
  showToast,
  statusToBadgeClass,
  temporalBadgeMeta,
  truncateText,
} from "./utils.js";
import { addSubtabMenu, searchFilterBar } from "./explorer_controls.js";
import { renderEgoGraph } from "./charts.js";

const EXPLORER_PREFS_KEY = "hakimi.inspector.explorer.v1";
import { EXPLORER_SUBTABS as VALID_SUBTABS } from "./router.js";
const VALID_WORKSPACE_KINDS = [
  "",
  "decision",
  "architecture",
  "pitfall",
  "handoff",
  "review",
  "status",
  "dialogue",
  "note",
];
const VALID_TRIAGE_STATUSES = ["pending", "approved", "skipped"];
const CORE_TRIAGE_CATEGORIES = ["preference", "milestone", "decision", "fact", "event"];
const VALID_ARCHIVE_STATES = ["all", "active", "summarized", "archived"];
const VALID_ORDERS = ["desc", "asc"];
const VALID_PAGE_LIMITS = [10, 20, 25, 50, 100];
const VALID_WORLD_LIMITS = [25, 50, 100];
const VALID_FACT_STATUSES = ["active", "superseded", "all"];
const VALID_NOTEBOOK_SECTIONS = ["", "pinned_contract", "manual_memo", "preference", "legacy_index"];
const VALID_WORLD_SECTIONS = ["experiences", "ledger", "interactions", "shares", "world_events"];
const VALID_SELF_TIERS = ["", "self_personal", "self_social"];
const VALID_MULTI_DOMAIN_VIEWS = ["all", "self", "sessions", "world"];
const SAFE_CATEGORY_RE = /^[\p{L}\p{N}_-]{1,32}$/u;
const EVIDENCE_PREVIEW_LIMIT = 12;
const SESSION_DETAIL_QUERY_MAX = 200;

function pickAllowed(val, allowed, fallback) {
  return allowed.includes(val) ? val : fallback;
}

function pickBoolean(val, fallback) {
  return typeof val === "boolean" ? val : fallback;
}

function pickAllowedLimit(val, fallback) {
  const n = Number.parseInt(val, 10);
  return Number.isFinite(n) && VALID_PAGE_LIMITS.includes(n) ? n : fallback;
}

function pickAllowedWorldLimit(val, fallback) {
  const n = Number.parseInt(val, 10);
  return Number.isFinite(n) && VALID_WORLD_LIMITS.includes(n) ? n : fallback;
}

function pickSafeCategory(val) {
  if (typeof val !== "string") return "";
  const trimmed = val.trim();
  if (!trimmed) return "";
  return SAFE_CATEGORY_RE.test(trimmed) ? trimmed : "";
}

function loadExplorerPrefs() {
  const defaults = {
    events: { archive_state: "all", order: "desc", limit: 25 },
    facts: { status: "active", category: "", limit: 25 },
    episodes: { limit: 20 },
    notebook: { section: "" },
    notes: { category: "" },
    world: { section: "ledger", include_settled: true, limit: 50 },
  };
  try {
    const rawText = window.localStorage.getItem(EXPLORER_PREFS_KEY);
    if (!rawText) return defaults;
    const raw = JSON.parse(rawText);
    if (!raw || typeof raw !== "object") return defaults;
    return {
      events: {
        archive_state: pickAllowed(
          raw.events?.archive_state,
          VALID_ARCHIVE_STATES,
          defaults.events.archive_state
        ),
        order: pickAllowed(raw.events?.order, VALID_ORDERS, defaults.events.order),
        limit: pickAllowedLimit(raw.events?.limit, defaults.events.limit),
      },
      facts: {
        status: pickAllowed(raw.facts?.status, VALID_FACT_STATUSES, defaults.facts.status),
        category: pickSafeCategory(raw.facts?.category),
        limit: pickAllowedLimit(raw.facts?.limit, defaults.facts.limit),
      },
      episodes: {
        limit: pickAllowedLimit(raw.episodes?.limit, defaults.episodes.limit),
      },
      notebook: {
        section: pickAllowed(
          raw.notebook?.section,
          VALID_NOTEBOOK_SECTIONS,
          defaults.notebook.section
        ),
      },
      notes: {
        category: pickSafeCategory(raw.notes?.category),
      },
      world: {
        section: pickAllowed(raw.world?.section, VALID_WORLD_SECTIONS, defaults.world.section),
        include_settled: pickBoolean(raw.world?.include_settled, defaults.world.include_settled),
        limit: pickAllowedWorldLimit(raw.world?.limit, defaults.world.limit),
      },
    };
  } catch {
    return defaults;
  }
}

function saveExplorerPrefs(state) {
  const payload = {
    events: {
      archive_state: pickAllowed(state.events.archive_state, VALID_ARCHIVE_STATES, "all"),
      order: pickAllowed(state.events.order, VALID_ORDERS, "desc"),
      limit: pickAllowedLimit(state.events.limit, 25),
    },
    facts: {
      status: pickAllowed(state.facts.status, VALID_FACT_STATUSES, "active"),
      category: pickSafeCategory(state.facts.category),
      limit: pickAllowedLimit(state.facts.limit, 25),
    },
    episodes: {
      limit: pickAllowedLimit(state.episodes.limit, 20),
    },
    notebook: {
      section: pickAllowed(state.notebook.section, VALID_NOTEBOOK_SECTIONS, ""),
    },
    notes: {
      category: pickSafeCategory(state.notes.category),
    },
    world: {
      section: pickAllowed(state.world.section, VALID_WORLD_SECTIONS, "ledger"),
      include_settled: pickBoolean(state.world.include_settled, true),
      limit: pickAllowedWorldLimit(state.world.limit, 50),
    },
  };
  try {
    window.localStorage.setItem(EXPLORER_PREFS_KEY, JSON.stringify(payload));
  } catch {
    // Ignore storage quota / privacy mode errors
  }
}

function makeRowKeydownHandler(onActivate) {
  return (ev) => {
    if (ev.key !== "Enter" && ev.key !== " ") return;
    if (ev.target instanceof Element && ev.target.closest("button, a, input, select, textarea")) {
      return;
    }
    if (ev.key === " ") ev.preventDefault();
    onActivate();
  };
}

/* ==========================================================================
   Global Evidence Slide-Over Drawer
   ========================================================================== */

export function createEvidenceDrawer({ api, onJumpToFact, onOpenChange } = {}) {
  const backdrop = document.getElementById("evidence-drawer");
  const drawerPanel = backdrop ? backdrop.querySelector(".drawer-panel") : null;
  const body = document.getElementById("drawer-body");
  const idLabel = document.getElementById("drawer-event-id");
  const closeBtn = document.getElementById("drawer-close-btn");

  const drawerReq = createLatestRequest();
  const drawerTrap = drawerPanel
    ? createFocusTrap(drawerPanel, {
        initialFocus: closeBtn || "#drawer-close-btn",
        returnFocus: true,
      })
    : null;
  let currentEventId = null;

  if (closeBtn) closeBtn.addEventListener("click", close);
  if (backdrop) {
    backdrop.addEventListener("click", (ev) => {
      if (ev.target === backdrop) close();
    });
  }

  function close() {
    const wasOpen = isOpen() || currentEventId !== null;
    currentEventId = null;
    drawerReq.cancel();
    if (backdrop) backdrop.hidden = true;
    if (drawerTrap) drawerTrap.deactivate();
    clear(body);
    if (idLabel) idLabel.textContent = "";
    if (wasOpen && typeof onOpenChange === "function") {
      onOpenChange(null);
    }
  }

  function isOpen() {
    return Boolean(backdrop && !backdrop.hidden);
  }

  async function open(eventId) {
    if (!backdrop || !body) return;
    const cleanId = String(eventId || "").trim();
    if (!cleanId) return;

    const wasOpen = isOpen();
    const req = drawerReq.begin();
    currentEventId = cleanId;
    backdrop.hidden = false;
    if (drawerTrap) drawerTrap.activate();
    if (wasOpen && closeBtn && drawerPanel && !drawerPanel.contains(document.activeElement)) {
      closeBtn.focus({ preventScroll: true });
    }
    if (idLabel) idLabel.textContent = cleanId;
    if (typeof onOpenChange === "function") {
      onOpenChange(cleanId);
    }
    clear(body);
    body.appendChild(
      el("div", { className: "loading-box" }, el("span", { className: "spinner" }), `正在读取 Layer 0 原话 ${cleanId}...`)
    );

    try {
      const ev = await api.get(`/api/explore/events/${encodeURIComponent(cleanId)}`, null, {
        signal: req.signal,
      });
      if (req.isStale()) return;
      renderEvent(ev);
    } catch (err) {
      if (req.isStale() || isAbortError(err)) return;
      clear(body);
      body.appendChild(
        el(
          "div",
          { className: "alert alert-error items-center justify-between flex-wrap" },
          el("span", { text: `无法加载原话证据 (${cleanId})：${err.message}` }),
          el("button", {
            type: "button",
            className: "btn btn-sm",
            text: "重试",
            onClick: () => open(cleanId),
          })
        )
      );
    }
  }

  function renderEvent(ev) {
    clear(body);
    if (idLabel) idLabel.textContent = `${ev.id} · seq #${ev.seq ?? "?"}`;

    const dialogue = ev.dialogue || {};
    const userText = String(dialogue.user || "");
    const assistantText = String(dialogue.assistant || "");
    const amendments = Array.isArray(ev.amendments) ? ev.amendments : [];
    const revFacts = Array.isArray(ev.reverse_facts) ? ev.reverse_facts : [];
    const revEpisodes = Array.isArray(ev.reverse_episodes) ? ev.reverse_episodes : [];

    // 1. Metadata Badges
    const metaCard = el(
      "div",
      { className: "card card-compact flex-col gap-2" },
      el(
        "div",
        { className: "flex flex-wrap gap-2 items-center" },
        badge(ev.source_badge || ev.source_client || "--", "badge-accent badge-mono"),
        badge(ev.archive_state || "active", statusToBadgeClass(ev.archive_state)),
        ev.tag ? badge(`#${ev.tag}`, "") : null,
        badge(`vector: ${ev.vector_kind || "none"}`, statusToBadgeClass(ev.vector_kind)),
        ev.batch_id ? badge(`batch: ${ev.batch_id}`, "badge-mono") : null
      ),
      el(
        "div",
        { className: "text-xs muted mono flex flex-wrap gap-3" },
        el("span", { text: `时间: ${ev.timestamp || formatTimestamp(ev.timestamp_utc)}` }),
        ev.conversation_id ? el("span", { text: `conv: ${ev.conversation_id}` }) : null
      ),
      ev.verbatim_sha256
        ? el("div", { className: "text-xs muted mono truncate", title: ev.verbatim_sha256, text: `SHA-256: ${ev.verbatim_sha256}` })
        : null
    );

    // 2. Verbatim Dialogue
    const dlgSection = el(
      "div",
      { className: "flex-col gap-2" },
      el("h4", { className: "section-title" }, "不可变原话对话", el("span", { className: "section-subtitle", text: "Immutable Layer 0 Verbatim" }))
    );

    if (userText || assistantText) {
      if (userText) {
        dlgSection.appendChild(
          el(
            "div",
            { className: "dialogue-turn user" },
            el("div", { className: "dialogue-speaker" }, el("span", { style: { color: "var(--sky)" }, text: "BOISER" }), el("span", { className: "text-xs muted mono", text: `${userText.length} chars` })),
            el("div", { className: "dialogue-text", text: userText })
          )
        );
      }
      if (assistantText) {
        dlgSection.appendChild(
          el(
            "div",
            { className: "dialogue-turn assistant" },
            el("div", { className: "dialogue-speaker" }, el("span", { style: { color: "var(--violet)" }, text: "哈基米" }), el("span", { className: "text-xs muted mono", text: `${assistantText.length} chars` })),
            el("div", { className: "dialogue-text", text: assistantText })
          )
        );
      }
    } else if (ev.verbatim) {
      dlgSection.appendChild(
        el("div", { className: "dialogue-turn" }, el("div", { className: "dialogue-text", text: ev.verbatim }))
      );
    } else {
      dlgSection.appendChild(el("div", { className: "empty-state", text: "(原话内容为空)" }));
    }

    // 3. Append-Only Amendments Timeline
    const amendSection = el(
      "div",
      { className: "flex-col gap-2" },
      el("h4", { className: "section-title" }, `只追加修订时间线 (${amendments.length})`, el("span", { className: "section-subtitle", text: "event_amendments" }))
    );
    if (amendments.length === 0) {
      amendSection.appendChild(el("div", { className: "text-xs muted", text: "无修订附注（原话保持原始状态）。" }));
    } else {
      const timeline = el("div", { className: "timeline" });
      for (const am of amendments) {
        timeline.appendChild(
          el(
            "div",
            { className: "timeline-item" },
            el(
              "div",
              { className: "flex items-center justify-between gap-2 mb-1" },
              el("div", { className: "flex items-center gap-2" }, badge(am.kind || "note", "badge-info"), am.author ? el("span", { className: "text-xs mono", text: am.author }) : null),
              el("span", { className: "text-xs muted mono", text: formatTimestamp(am.created_at) })
            ),
            el("div", { className: "text-sm", style: { whiteSpace: "pre-wrap" }, text: am.content || "" })
          )
        );
      }
      amendSection.appendChild(timeline);
    }

    // 4. Reverse-linked Facts & Episodes
    const revSection = el(
      "div",
      { className: "flex-col gap-2" },
      el("h4", { className: "section-title" }, "反向引用关系", el("span", { className: "section-subtitle", text: `Facts (${revFacts.length}) · Episodes (${revEpisodes.length})` }))
    );

    if (revFacts.length === 0 && revEpisodes.length === 0) {
      revSection.appendChild(el("div", { className: "text-xs muted", text: "暂无其他记忆引用该条原话。" }));
    } else {
      for (const f of revFacts) {
        const statusMeta = temporalBadgeMeta(factTemporalStatus(f));
        const jumpBtn =
          typeof onJumpToFact === "function"
            ? el("button", {
                type: "button",
                className: "btn btn-sm btn-ghost",
                text: "跳转图谱 →",
                onClick: () => {
                  close();
                  onJumpToFact(f.id);
                },
              })
            : null;
        revSection.appendChild(
          el(
            "div",
            { className: "card card-compact flex-col gap-1" },
            el(
              "div",
              { className: "flex items-center justify-between gap-2" },
              el(
                "div",
                { className: "flex items-center gap-2 flex-wrap" },
                badge("FACT", "badge-accent"),
                badge(statusMeta.label.toLowerCase(), statusMeta.cls, statusMeta.title),
                el("strong", { className: "text-sm", text: f.topic || f.id })
              ),
              jumpBtn
            ),
            el("div", { className: "text-xs secondary", text: truncateText(f.text, 160) })
          )
        );
      }
      for (const ep of revEpisodes) {
        revSection.appendChild(
          el(
            "div",
            { className: "card card-compact flex-col gap-1" },
            el(
              "div",
              { className: "flex items-center gap-2 flex-wrap" },
              badge("EPISODE", "badge-violet"),
              badge(ep.period || ep.month || ep.id, "badge-mono")
            ),
            el("div", { className: "text-xs secondary", text: truncateText(ep.overview, 180) })
          )
        );
      }
    }

    body.appendChild(metaCard);
    body.appendChild(dlgSection);
    body.appendChild(amendSection);
    body.appendChild(revSection);
  }

  return { open, close, isOpen };
}

/* ==========================================================================
   Memory Explorer Controller (5 Sub-tabs)
   ========================================================================== */

export function createExplorerController({
  api,
  onOpenEvidence,
  onSubtabChange,
  onFactSelect,
  onDataMutated = null,
} = {}) {
  const container = document.getElementById("explorer-content");
  const subtabBtns = Array.from(document.querySelectorAll("#view-explorer .subtab-btn"));

  const tabReq = createLatestRequest();
  const factGraphReq = createLatestRequest();
  const sessionDetailReq = createLatestRequest();

  let activeSubtab = "events";

  const savedPrefs = loadExplorerPrefs();

  // Per-subtab filter/pagination state (only enumerated choices restored from localStorage)
  const state = {
    events: {
      source: "",
      archive_state: savedPrefs.events.archive_state,
      tag: "",
      q: "",
      order: savedPrefs.events.order,
      limit: savedPrefs.events.limit,
      offset: 0,
    },
    facts: {
      status: savedPrefs.facts.status,
      category: savedPrefs.facts.category,
      tag: "",
      entity: "",
      q: "",
      limit: savedPrefs.facts.limit,
      offset: 0,
      selectedId: null,
    },
    episodes: { month: "", tag: "", q: "", limit: savedPrefs.episodes.limit, offset: 0 },
    notebook: { section: savedPrefs.notebook.section, tag: "", q: "" },
    notes: { category: savedPrefs.notes.category, tag: "", q: "", selectedSlug: null },
    workspaces: {
      workspace_id: "",
      kind: "",
      harness: "",
      q: "",
      include_superseded: false,
      limit: 30,
      offset: 0,
    },
    timeline: {
      entity: "DX4600",
      limit: 100,
    },
    triage: {
      status: "pending",
      category: "",
      q: "",
      limit: 25,
      offset: 0,
    },
    sessions: { q: "", selectedScope: null, detailQ: "" },
    self: { tier: "", domain_scope: "", source: "", limit: 50 },
    multiDomainView: "all",
    world: {
      section: savedPrefs.world.section,
      include_settled: savedPrefs.world.include_settled,
      limit: savedPrefs.world.limit,
    },
  };

  const selectMore = addSubtabMenu(subtabBtns.filter(btn => EPISODES || btn.dataset.subtab !== "episodes"), switchSubtab);
  function syncSubtabButtons() {
    selectMore(activeSubtab);
    for (const btn of subtabBtns) {
      if (!EPISODES && btn.dataset.subtab === "episodes") {
        btn.hidden = true;
      }
      const isSelected = btn.dataset.subtab === activeSubtab;
      btn.classList.toggle("active", isSelected);
      btn.setAttribute("aria-selected", isSelected ? "true" : "false");
    }
  }

  for (const btn of subtabBtns) {
    if (!EPISODES && btn.dataset.subtab === "episodes") {
      btn.hidden = true;
    }
    btn.addEventListener("click", () => {
      switchSubtab(btn.dataset.subtab);
    });
  }
  syncSubtabButtons();

  function getActiveSubtab() {
    return activeSubtab;
  }

  function switchSubtab(name) {
    activeSubtab = pickAllowed(name, VALID_SUBTABS, "events");
    syncSubtabButtons();
    if (typeof onSubtabChange === "function") {
      onSubtabChange(activeSubtab);
    }
    return loadCurrent();
  }

  async function jumpToEntityTimeline(entityName) {
    const clean = String(entityName || "").trim().replace(/^@+/, "");
    if (!clean) return;
    state.timeline.entity = clean;
    activeSubtab = "timeline";
    syncSubtabButtons();
    if (typeof onSubtabChange === "function") {
      onSubtabChange(activeSubtab);
    }
    return loadCurrent();
  }

  async function jumpToFact(factId) {
    const targetId = factId ? String(factId).trim() : null;
    state.facts.status = "all";
    state.facts.selectedId = targetId;
    state.facts.openDetail = Boolean(targetId);
    activeSubtab = "facts";
    syncSubtabButtons();
    if (typeof onSubtabChange === "function") {
      onSubtabChange(activeSubtab);
    }
    if (typeof onFactSelect === "function") {
      onFactSelect(targetId);
    }
    return loadCurrent();
  }

  async function loadCurrent() {
    if (!container) return;
    const req = tabReq.begin();
    factGraphReq.cancel();
    sessionDetailReq.cancel();

    container.querySelector(".filter-sheet[open]")?.close();
    clear(container);
    container.appendChild(
      el("div", { className: "loading-box" }, el("span", { className: "spinner" }), "加载记忆浏览器数据…")
    );
    try {
      if (activeSubtab === "events") await renderEventsTab(req);
      else if (activeSubtab === "facts") await renderFactsTab(req);
      else if (activeSubtab === "episodes" && EPISODES) await renderEpisodesTab(req);
      else if (activeSubtab === "notebook_notes") await renderNotebookNotesTab(req);
      else if (activeSubtab === "workspaces") await renderWorkspacesTab(req);
      else if (activeSubtab === "timeline") await renderTimelineTab(req);
      else if (activeSubtab === "triage") await renderTriageTab(req);
      else if (activeSubtab === "sessions_world") await renderSessionsWorldTab(req);
    } catch (err) {
      if (req.isStale() || isAbortError(err)) return;
      clear(container);
      container.appendChild(
        el(
          "div",
          { className: "alert alert-error items-center justify-between flex-wrap" },
          el("span", { text: `加载失败：${err.message}` }),
          el("button", {
            type: "button",
            className: "btn btn-sm",
            text: "重试",
            onClick: () => loadCurrent(),
          })
        )
      );
    }
  }

  /* ---------- Sub-tab 1: Layer 0 Events ---------- */
  async function renderEventsTab(req) {
    const st = state.events;
    const data = await api.get(
      "/api/explore/events",
      {
        source: st.source,
        archive_state: st.archive_state,
        tag: st.tag,
        q: st.q,
        order: st.order,
        limit: st.limit,
        offset: st.offset,
      },
      { signal: req.signal }
    );
    if (req.isStale()) return;

    clear(container);
    const items = Array.isArray(data.items) ? data.items : [];
    const sources = Array.isArray(data.sources) ? data.sources : [];

    // Filter Bar
    const sourceSel = el(
      "select",
      { id: "exp-events-source", className: "select" },
      el("option", { value: "", text: "全部来源" }),
      ...sources.map((s) => el("option", { value: s, text: s, selected: st.source === s }))
    );
    const stateSel = el(
      "select",
      {
        id: "exp-events-state",
        className: "select",
        onChange: e => {
          if (e.target.closest(".filter-sheet")) return;
          st.archive_state = stateSel.value;
          saveExplorerPrefs(state);
        },
      },
      ...["all", "active", "summarized", "archived"].map((v) =>
        el("option", { value: v, text: ({ all: "全部处理状态", active: "活跃", summarized: "已摘要", archived: "已归档" })[v], selected: st.archive_state === v })
      )
    );
    stateSel.value = st.archive_state;
    const tagInp = el("input", { id: "exp-events-tag", className: "input mono", value: st.tag, placeholder: "标签筛选..." });
    const qInp = el("input", { id: "exp-events-q", className: "input", value: st.q, placeholder: "搜索对话原文" });

    const orderPills = el(
      "div",
      { className: "pill-group", role: "group", "aria-labelledby": "exp-events-order-label" },
      ...[
        { val: "desc", label: "最新优先" },
        { val: "asc", label: "最早优先" },
      ].map((opt) =>
        el("button", {
          type: "button",
          className: `pill-toggle ${st.order === opt.val ? "active" : ""}`,
          "aria-pressed": st.order === opt.val ? "true" : "false",
          text: opt.label,
          onClick: () => {
            if (st.order === opt.val) return;
            st.source = sourceSel.value;
            st.archive_state = stateSel.value;
            st.tag = tagInp.value.trim();
            st.q = qInp.value.trim();
            st.order = opt.val;
            st.offset = 0;
            saveExplorerPrefs(state);
            loadCurrent();
          },
        })
      )
    );

    const applyFilter = () => {
      st.source = sourceSel.value;
      st.archive_state = stateSel.value;
      st.tag = tagInp.value.trim();
      st.q = qInp.value.trim();
      st.offset = 0;
      saveExplorerPrefs(state);
      loadCurrent();
    };

    const filterForm = searchFilterBar(
      {
        className: "filter-bar card card-compact",
        onSubmit: (e) => {
          e.preventDefault();
          applyFilter();
        },
      },
      el("div", { className: "field-group result-options" },
        el("span", { id: "exp-events-order-label", className: "field-label", text: "时间排序" }),
        el("span", { className: "result-count", text: `共 ${formatInt(data.total)} 条` }), orderPills),
      el("div", { className: "field-group" }, el("label", { for: "exp-events-source", className: "field-label", text: "来源客户端" }), sourceSel),
      el("div", { className: "field-group" }, el("label", { for: "exp-events-state", className: "field-label", text: "处理状态" }), stateSel),
      el("div", { className: "field-group" }, el("label", { for: "exp-events-tag", className: "field-label", text: "标签" }), tagInp),
      el("div", { className: "field-group grow" }, el("label", { for: "exp-events-q", className: "field-label", text: "原话全文检索" }), qInp),
      el("button", { type: "submit", className: "btn btn-primary", text: "筛选" })
    );

    container.appendChild(filterForm);

    if (!items.length) {
      container.appendChild(el("div", { className: "empty-state", text: "未找到符合条件的原话。" }));
      return;
    }

    const tbody = el("tbody");
    for (const ev of items) {
      const dlg = ev.dialogue || {};
      const uPrev = truncateText(dlg.user || ev.verbatim || "", 90);
      const aPrev = truncateText(dlg.assistant || "", 90);
      const amCount = Array.isArray(ev.amendments) ? ev.amendments.length : 0;
      const openEvent = () => onOpenEvidence(ev.id);

      tbody.appendChild(
        el(
          "tr",
          {
            className: "clickable",
            tabindex: "0",
            onClick: openEvent,
            onKeydown: makeRowKeydownHandler(openEvent),
          },
          el(
            "td",
            null,
            el("div", { className: "mono text-xs", style: { fontWeight: "600" }, text: `#${ev.seq ?? "?"}` }),
            el("div", { className: "mono text-xs muted", text: ev.timestamp || formatTimestamp(ev.timestamp_utc) })
          ),
          el(
            "td",
            null,
            el("div", { className: "flex flex-wrap gap-1" },
              badge(ev.source_badge || ev.source_client, "badge-accent badge-mono"),
              badge(ev.archive_state, statusToBadgeClass(ev.archive_state)),
              ev.tag ? badge(`#${ev.tag}`, "") : null,
              amCount > 0 ? badge(`修订 ×${amCount}`, "badge-violet") : null
            )
          ),
          el(
            "td",
            null,
            uPrev ? el("div", { className: "text-sm" }, el("strong", { style: { color: "var(--sky)" }, text: "BOISER: " }), uPrev) : null,
            aPrev ? el("div", { className: "text-xs secondary mt-1" }, el("strong", { style: { color: "var(--violet)" }, text: "哈基米: " }), aPrev) : null
          ),
          el("td", { className: "text-right" }, evidenceChip(ev.id, onOpenEvidence))
        )
      );
    }

    container.appendChild(
      el(
        "div",
        { className: "table-wrap event-list" },
        el(
          "table",
          { className: "data-table", "aria-label": "对话原文" },
          el(
            "thead",
            null,
            el(
              "tr",
              null,
              el("th", { text: "序号与时间" }),
              el("th", { text: "来源与状态" }),
              el("th", { text: "原话预览" }),
              el("th", { className: "text-right", text: "证据 ID" })
            )
          ),
          tbody
        )
      )
    );

    container.appendChild(
      buildPagination({
        total: data.total || 0,
        limit: st.limit,
        offset: st.offset,
        onChange: (nextOffset) => {
          st.offset = nextOffset;
          loadCurrent();
        },
      })
    );
  }

  /* ---------- Sub-tab 2: Layer 2 Semantic Facts & 1-Hop Ego-Graph ---------- */
  async function renderFactsTab(req) {
    const st = state.facts;
    const data = await api.get(
      "/api/explore/facts",
      {
        status: st.status,
        category: st.category,
        tag: st.tag,
        entity: st.entity,
        q: st.q,
        limit: st.limit,
        offset: st.offset,
      },
      { signal: req.signal }
    );
    if (req.isStale()) return;

    clear(container);
    const items = Array.isArray(data.items) ? data.items : [];
    const counts = data.counts || {};
    const categories = Array.isArray(data.categories) ? data.categories : [];

    const catSel = el(
      "select",
      {
        id: "exp-facts-category",
        className: "select",
        onChange: e => {
          if (e.target.closest(".filter-sheet")) return;
          st.category = catSel.value;
          saveExplorerPrefs(state);
        },
      },
      el("option", { value: "", text: "全部分类" }),
      ...categories.map((c) => el("option", { value: c, text: c, selected: st.category === c }))
    );
    if (st.category && categories.includes(st.category)) {
      catSel.value = st.category;
    }
    const tagInp = el("input", {
      id: "exp-facts-tag",
      type: "text",
      className: "input mono",
      value: st.tag,
      placeholder: "标签筛选...",
    });
    const entityInp = el("input", {
      id: "exp-facts-entity",
      type: "text",
      className: "input mono",
      value: st.entity,
      placeholder: "实体筛选...",
    });
    const qInp = el("input", {
      id: "exp-facts-q",
      type: "text",
      className: "input",
      value: st.q,
      placeholder: "搜索主题、事实或实体",
    });

    // Status pills + filters
    const statusPills = el(
      "div",
      { className: "pill-group", role: "group", "aria-labelledby": "exp-facts-status-label" },
      ...[
        { val: "active", label: `当前 ${formatInt(counts.active)}` },
        { val: "superseded", label: `已替代 ${formatInt(counts.superseded)}` },
        { val: "all", label: `全部 ${formatInt(counts.all)}` },
      ].map((opt) =>
        el("button", {
          type: "button",
          className: `pill-toggle ${st.status === opt.val ? "active" : ""}`,
          "aria-pressed": st.status === opt.val ? "true" : "false",
          text: opt.label,
          onClick: () => {
            st.status = opt.val;
            st.category = catSel.value;
            st.tag = tagInp.value.trim();
            st.entity = entityInp.value.trim();
            st.q = qInp.value.trim();
            st.offset = 0;
            st.selectedId = null;
            saveExplorerPrefs(state);
            loadCurrent();
          },
        })
      )
    );

    const filterForm = searchFilterBar(
      {
        className: "filter-bar card card-compact",
        onSubmit: (e) => {
          e.preventDefault();
          st.category = catSel.value;
          st.tag = tagInp.value.trim();
          st.entity = entityInp.value.trim();
          st.q = qInp.value.trim();
          st.offset = 0;
          st.selectedId = null;
          saveExplorerPrefs(state);
          loadCurrent();
        },
      },
      el("div", { className: "field-group result-options" }, el("span", { id: "exp-facts-status-label", className: "field-label", text: "双时态状态" }), statusPills),
      el("div", { className: "field-group" }, el("label", { for: "exp-facts-category", className: "field-label", text: "分类" }), catSel),
      el("div", { className: "field-group" }, el("label", { for: "exp-facts-tag", className: "field-label", text: "标签" }), tagInp),
      el("div", { className: "field-group" }, el("label", { for: "exp-facts-entity", className: "field-label", text: "实体" }), entityInp),
      el("div", { className: "field-group grow" }, el("label", { for: "exp-facts-q", className: "field-label", text: "搜索" }), qInp),
      el("button", { type: "submit", className: "btn btn-primary", text: "筛选" })
    );

    container.appendChild(filterForm);

    const detailPanel = el("div", { className: "flex-col gap-3" });
    const back = el("button", {
      type: "button", className: "btn fact-return", text: "← 返回事实列表",
      onClick: () => {
        split.classList.remove("reading-fact");
        onFactSelect?.(null);
        (tbody.querySelector(".selected") || qInp).focus();
      },
    });
    const split = el("div", { className: "facts-split" });
    const showDetail = () => {
      split.classList.add("reading-fact");
      if (back.offsetWidth) {
        back.focus({ preventScroll: true });
        back.scrollIntoView({ block: "start" });
      }
    };
    const selectedId = st.selectedId || (items[0] ? items[0].id : null);
    st.selectedId = selectedId;
    if (typeof onFactSelect === "function") {
      onFactSelect(selectedId || null);
    }

    const tbody = el("tbody");
    for (const f of items) {
      const isSelected = f.id === st.selectedId;
      const statusMeta = temporalBadgeMeta(factTemporalStatus(f));
      const tr = el("tr", {
        className: `clickable ${isSelected ? "selected" : ""}`,
        tabindex: "0",
        dataset: { factId: f.id },
      });
      const selectFact = () => {
        st.selectedId = f.id;
        for (const rowEl of tbody.querySelectorAll("tr")) rowEl.classList.remove("selected");
        tr.classList.add("selected");
        if (typeof onFactSelect === "function") {
          onFactSelect(f.id || null);
        }
        showDetail();
        loadFactDetailAndGraph(f.id, detailPanel);
      };
      tr.addEventListener("click", selectFact);
      tr.addEventListener("keydown", makeRowKeydownHandler(selectFact));
      tr.appendChild(
        el(
          "td",
          null,
          el(
            "div",
            { className: "flex items-center gap-1 flex-wrap mb-1" },
            badge(statusMeta.label, statusMeta.cls, statusMeta.title),
            badge(f.category || "fact", "badge-info"),
            badge(`heat:${f.heat ?? 1}`, "badge-mono")
          ),
          el("div", { style: { fontWeight: "650" }, text: f.topic || f.id }),
          el("div", { className: "text-xs secondary mt-1", text: truncateText(f.text, 110) })
        )
      );
      tr.appendChild(
        el(
          "td",
          { className: "text-xs mono muted" },
          el("div", { text: formatTimestamp(f.updated_at) }),
          el("div", { text: `实体 ${(f.entities || []).length} · 证据 ${(f.evidence_event_ids || []).length}` })
        )
      );
      tbody.appendChild(tr);
    }

    const leftCol = el(
      "div",
      null,
      items.length
        ? el(
            "div",
            { className: "table-wrap" },
            el(
              "table",
              { className: "data-table" },
              el("thead", null, el("tr", null, el("th", { text: "语义事实与关联图谱" }), el("th", { text: "更新 / 统计" }))),
              tbody
            )
          )
        : el("div", { className: "empty-state", text: "当前筛选条件下无语义事实。" }),
      buildPagination({
        total: data.total || 0,
        limit: st.limit,
        offset: st.offset,
        onChange: (nextOffset) => {
          st.offset = nextOffset;
          loadCurrent();
        },
      })
    );

    split.append(leftCol, el("div", { className: "fact-reader" }, back, detailPanel));
    container.appendChild(split);
    if (st.openDetail) showDetail();
    st.openDetail = false;

    if (selectedId) {
      await loadFactDetailAndGraph(selectedId, detailPanel);
    } else {
      detailPanel.appendChild(el("div", { className: "empty-state", text: "选择左侧任意语义事实以查看双时态元数据与 1-Hop 实体图谱。" }));
    }
  }

  async function loadFactDetailAndGraph(factId, targetPanel) {
    const req = factGraphReq.begin();
    clear(targetPanel);
    targetPanel.appendChild(
      el("div", { className: "card loading-box" }, el("span", { className: "spinner" }), `加载事实 ${factId} 及其 1-Hop 图谱...`)
    );

    try {
      const graphData = await api.get(
        `/api/explore/facts/${encodeURIComponent(factId)}/graph`,
        null,
        { signal: req.signal }
      );
      if (req.isStale()) return;
      const fact = graphData.center_fact || {};
      clear(targetPanel);

      const evIds = Array.isArray(fact.evidence_event_ids) ? fact.evidence_event_ids : [];
      const tags = Array.isArray(fact.tags) ? fact.tags : [];
      const entities = Array.isArray(fact.entities) ? fact.entities : [];
      const statusMeta = temporalBadgeMeta(factTemporalStatus(fact));

      const detailCard = el(
        "div",
        { className: "card flex-col gap-3" },
        el(
          "div",
          { className: "flex items-center justify-between flex-wrap gap-2" },
          el(
            "div",
            { className: "flex items-center gap-2 flex-wrap" },
            badge(statusMeta.label, statusMeta.cls, statusMeta.title),
            badge(fact.category || "event", "badge-info"),
            badge(fact.vector_kind || "none", statusToBadgeClass(fact.vector_kind)),
            badge(`heat=${fact.heat ?? 1}`, "badge-mono")
          ),
          el("span", { className: "mono text-xs muted", text: fact.id || factId })
        ),
        el("h4", { style: { margin: "0", fontSize: "16px" }, text: fact.topic || "(无主题)" }),
        el("div", { className: "result-content", text: fact.text || "(空)" }),
        el(
          "div",
          { className: "breakdown-grid" },
          kvCell("valid_from", formatTimestamp(fact.valid_from)),
          kvCell("valid_until", fact.valid_until ? formatTimestamp(fact.valid_until) : "∞ (现行)"),
          kvCell("superseded_by", fact.superseded_by || "—"),
          kvCell("source", fact.source || "—"),
          kvCell("created_at", formatTimestamp(fact.created_at)),
          kvCell("updated_at", formatTimestamp(fact.updated_at))
        ),
        tags.length || entities.length
          ? el(
              "div",
              { className: "flex flex-wrap gap-1 items-center" },
              ...tags.map((t) => badge(`#${t}`, "")),
              ...entities.map((e) =>
                el("button", {
                  type: "button",
                  className: "badge badge-warn entity-jump-chip",
                  title: `查看实体 @${e} 的双时态演化时间线`,
                  text: `@${e} →`,
                  onClick: () => jumpToEntityTimeline(e),
                })
              )
            )
          : null,
        el(
          "div",
          { className: "flex flex-wrap items-center gap-2" },
          el("span", { className: "text-xs muted", text: "Layer 0 原话证据:" }),
          ...(evIds.length
            ? evIds.map((eid) => evidenceChip(eid, onOpenEvidence))
            : [el("span", { className: "text-xs muted", text: "无绑定证据 ID" })])
        )
      );

      const graphCard = el(
        "div",
        { className: "card card-compact flex-col gap-2" },
        el(
          "div",
          { className: "section-header", style: { marginBottom: "4px" } },
          el("h4", { className: "section-title" }, "交互式 1-Hop 实体关系图谱", el("span", { className: "section-subtitle", text: "点击相邻事实节点跳转" }))
        ),
        renderEgoGraph(graphData, {
          onSelectFact: (neighborFactId) => {
            state.facts.selectedId = neighborFactId;
            if (typeof onFactSelect === "function") {
              onFactSelect(neighborFactId || null);
            }
            const rows = container ? container.querySelectorAll(".facts-split tbody tr") : [];
            for (const rowEl of rows) {
              rowEl.classList.toggle("selected", rowEl.dataset.factId === neighborFactId);
            }
            loadFactDetailAndGraph(neighborFactId, targetPanel);
          },
        })
      );

      targetPanel.appendChild(detailCard);
      targetPanel.appendChild(graphCard);
    } catch (err) {
      if (req.isStale() || isAbortError(err)) return;
      clear(targetPanel);
      targetPanel.appendChild(
        el(
          "div",
          { className: "alert alert-error items-center justify-between flex-wrap" },
          el("span", { text: `加载事实图谱失败：${err.message}` }),
          el("button", {
            type: "button",
            className: "btn btn-sm",
            text: "重试",
            onClick: () => loadFactDetailAndGraph(factId, targetPanel),
          })
        )
      );
    }
  }

  /* ---------- Sub-tab 3: Layer 2 Episodes ---------- */
  async function renderEpisodesTab(req) {
    const st = state.episodes;
    const data = await api.get(
      "/api/explore/episodes",
      {
        month: st.month,
        tag: st.tag,
        q: st.q,
        limit: st.limit,
        offset: st.offset,
      },
      { signal: req.signal }
    );
    if (req.isStale()) return;
    clear(container);
    const items = Array.isArray(data.items) ? data.items : [];
    const months = Array.isArray(data.months) ? data.months : [];

    const monthSel = el(
      "select",
      { id: "exp-episodes-month", className: "select" },
      el("option", { value: "", text: "全部月份" }),
      ...months.map((m) => el("option", { value: m, text: m, selected: st.month === m }))
    );
    const tagInp = el("input", { id: "exp-episodes-tag", className: "input mono", value: st.tag, placeholder: "标签..." });
    const qInp = el("input", { id: "exp-episodes-q", className: "input", value: st.q, placeholder: "搜索情景摘要或要点..." });

    container.appendChild(
      searchFilterBar(
        {
          className: "filter-bar card card-compact",
          onSubmit: (e) => {
            e.preventDefault();
            st.month = monthSel.value;
            st.tag = tagInp.value.trim();
            st.q = qInp.value.trim();
            st.offset = 0;
            loadCurrent();
          },
        },
        el("div", { className: "field-group" }, el("label", { for: "exp-episodes-month", className: "field-label", text: "归档月份" }), monthSel),
        el("div", { className: "field-group" }, el("label", { for: "exp-episodes-tag", className: "field-label", text: "标签" }), tagInp),
        el("div", { className: "field-group grow" }, el("label", { for: "exp-episodes-q", className: "field-label", text: "关键词" }), qInp),
        el("button", { type: "submit", className: "btn btn-primary", text: "筛选" })
      )
    );

    if (!items.length) {
      container.appendChild(el("div", { className: "empty-state", text: "暂无归档情景摘要 (Episodes)。" }));
      return;
    }

    const list = el("div", { className: "flex-col gap-3" });
    for (const ep of items) {
      const bullets = Array.isArray(ep.bullets) ? ep.bullets : [];
      const evIds = Array.isArray(ep.evidence_event_ids) ? ep.evidence_event_ids : [];
      const tags = Array.isArray(ep.tags) ? ep.tags : [];

      const evWrap = el("div", { className: "flex flex-wrap items-center gap-1" });
      evWrap.appendChild(el("span", { className: "text-xs muted", text: `原话证据 (${evIds.length}):` }));
      if (!evIds.length) {
        evWrap.appendChild(el("span", { className: "text-xs muted", text: "无" }));
      } else {
        const extraChips = [];
        evIds.forEach((eid, idx) => {
          const chip = evidenceChip(eid, onOpenEvidence);
          if (idx >= EVIDENCE_PREVIEW_LIMIT) {
            chip.hidden = true;
            extraChips.push(chip);
          }
          evWrap.appendChild(chip);
        });
        if (extraChips.length > 0) {
          let evExpanded = false;
          const moreBtn = el("button", {
            type: "button",
            className: "btn btn-xs btn-ghost mono",
            "aria-expanded": "false",
            text: `+${extraChips.length} 更多`,
            onClick: () => {
              evExpanded = !evExpanded;
              for (const chip of extraChips) {
                chip.hidden = !evExpanded;
              }
              moreBtn.setAttribute("aria-expanded", evExpanded ? "true" : "false");
              moreBtn.textContent = evExpanded ? "收起" : `+${extraChips.length} 更多`;
            },
          });
          evWrap.appendChild(moreBtn);
        }
      }

      list.appendChild(
        el(
          "article",
          { className: "card flex-col gap-2" },
          el(
            "div",
            { className: "flex items-center justify-between flex-wrap gap-2" },
            el(
              "div",
              { className: "flex items-center gap-2 flex-wrap" },
              badge(ep.period || ep.month || "--", "badge-accent badge-mono"),
              badge(`batch:${ep.batch_id || "--"}`, "badge-mono"),
              badge(ep.mode || "llm", "badge-info"),
              badge(`vec:${ep.vector_kind || "none"}`, statusToBadgeClass(ep.vector_kind))
            ),
            el("span", { className: "text-xs muted mono", text: formatTimestamp(ep.created_at) })
          ),
          el("div", { style: { fontWeight: "600" }, text: ep.overview || "(无概述)" }),
          bullets.length
            ? el(
                "ul",
                { style: { margin: "4px 0", paddingLeft: "20px" }, className: "text-sm secondary flex-col gap-1" },
                ...bullets.map((b) => el("li", { text: String(b) }))
              )
            : null,
          el(
            "div",
            { className: "flex flex-wrap items-center justify-between gap-2 mt-1" },
            el("div", { className: "flex flex-wrap gap-1" }, ...tags.map((t) => badge(`#${t}`, ""))),
            evWrap
          )
        )
      );
    }

    container.appendChild(list);
    container.appendChild(
      buildPagination({
        total: data.total || 0,
        limit: st.limit,
        offset: st.offset,
        onChange: (nextOffset) => {
          st.offset = nextOffset;
          loadCurrent();
        },
      })
    );
  }

  /* ---------- Sub-tab 4: Layer 1 Notebook & Notes ---------- */
  async function renderNotebookNotesTab(req) {
    const [nbData, notesData] = await Promise.all([
      api.get(
        "/api/explore/notebook",
        {
          section: state.notebook.section,
          tag: state.notebook.tag,
          q: state.notebook.q,
          include_revisions: "true",
        },
        { signal: req.signal }
      ),
      api.get(
        "/api/explore/notes",
        {
          category: state.notes.category,
          tag: state.notes.tag,
          q: state.notes.q,
        },
        { signal: req.signal }
      ),
    ]);
    if (req.isStale()) return;

    clear(container);
    const entries = Array.isArray(nbData.entries) ? nbData.entries : [];
    const notes = Array.isArray(notesData.items) ? notesData.items : [];
    const evergreenMd = typeof nbData.evergreen_markdown === "string" ? nbData.evergreen_markdown : "";
    const pinnedChars = nbData.pinned_chars ?? evergreenMd.length;

    // Left: Notebook + Evergreen Preview + Revisions
    const nbSectionSel = el(
      "select",
      {
        id: "exp-notebook-section",
        className: "select",
        onChange: e => {
          if (e.target.closest(".filter-sheet")) return;
          state.notebook.section = nbSectionSel.value;
          saveExplorerPrefs(state);
        },
      },
      el("option", { value: "", text: "全部分区 (Section)" }),
      ...["pinned_contract", "manual_memo", "preference", "legacy_index"].map((sec) =>
        el("option", { value: sec, text: sec, selected: state.notebook.section === sec })
      )
    );
    nbSectionSel.value = state.notebook.section;
    const nbTagInp = el("input", {
      id: "exp-notebook-tag",
      type: "text",
      className: "input mono",
      value: state.notebook.tag,
      placeholder: "标签筛选...",
    });
    const nbQInp = el("input", {
      id: "exp-notebook-q",
      type: "text",
      className: "input",
      value: state.notebook.q,
      placeholder: "搜索小本本条目...",
    });

    const nbCol = el(
      "div",
      { className: "card flex-col gap-3" },
      el(
        "div",
        { className: "section-header", style: { marginBottom: "0" } },
        el("h4", { className: "section-title" }, "常青小本本", el("span", { className: "section-subtitle", text: `${entries.length} 条 · ${formatInt(pinnedChars)} chars` }))
      ),
      searchFilterBar(
        {
          className: "filter-bar filter-bar--compact",
          onSubmit: (e) => {
            e.preventDefault();
            state.notebook.section = nbSectionSel.value;
            state.notebook.tag = nbTagInp.value.trim();
            state.notebook.q = nbQInp.value.trim();
            saveExplorerPrefs(state);
            loadCurrent();
          },
        },
        el("div", { className: "field-group" }, el("label", { for: "exp-notebook-section", className: "field-label", text: "分区" }), nbSectionSel),
        el("div", { className: "field-group" }, el("label", { for: "exp-notebook-tag", className: "field-label", text: "标签" }), nbTagInp),
        el("div", { className: "field-group grow" }, el("label", { for: "exp-notebook-q", className: "field-label", text: "搜索" }), nbQInp),
        el("button", { type: "submit", className: "btn btn-sm btn-primary", text: "筛选" })
      )
    );

    // Collapsible Evergreen Markdown Preview Card (above notebook entries list)
    let evergreenExpanded = false;
    const evergreenBodyId = "exp-notebook-evergreen-body";
    const evergreenBody = el("div", {
      id: evergreenBodyId,
      className: "md-preview is-collapsed",
    });
    if (evergreenMd.trim()) {
      evergreenBody.appendChild(renderSafeMarkdown(evergreenMd));
    } else {
      evergreenBody.appendChild(el("div", { className: "text-xs muted", text: "常青小本本全文为空。" }));
    }

    const syncEvergreenFade = () => {
      if (!evergreenBody.isConnected) return;
      if (!evergreenExpanded) {
        evergreenBody.classList.toggle(
          "has-fade",
          evergreenBody.scrollHeight > evergreenBody.clientHeight + 2
        );
      } else {
        evergreenBody.classList.remove("has-fade");
      }
    };

    const evergreenCopyBtn = el("button", {
      type: "button",
      className: "btn btn-sm btn-ghost",
      disabled: !evergreenMd.trim(),
      text: "复制",
      onClick: async () => {
        if (!evergreenMd) return;
        try {
          if (!navigator.clipboard || typeof navigator.clipboard.writeText !== "function") {
            throw new Error("当前浏览器环境不支持剪贴板 API");
          }
          await navigator.clipboard.writeText(evergreenMd);
          showToast("已复制常青小本本全文", "ok");
        } catch (err) {
          showToast(`复制失败：${err?.message || "剪贴板访问被拒绝"}`, "error");
        }
      },
    });

    const evergreenToggleBtn = el("button", {
      type: "button",
      className: "btn btn-sm btn-ghost",
      "aria-expanded": "false",
      "aria-controls": evergreenBodyId,
      text: "展开",
      onClick: () => {
        evergreenExpanded = !evergreenExpanded;
        evergreenBody.classList.toggle("is-collapsed", !evergreenExpanded);
        evergreenToggleBtn.setAttribute("aria-expanded", evergreenExpanded ? "true" : "false");
        evergreenToggleBtn.textContent = evergreenExpanded ? "收起" : "展开";
        syncEvergreenFade();
      },
    });

    const evergreenCard = el(
      "div",
      { className: "card card-compact flex-col gap-2" },
      el(
        "div",
        { className: "flex items-center justify-between gap-2 flex-wrap" },
        el(
          "div",
          { className: "flex items-center gap-2 flex-wrap" },
          el("strong", { className: "text-sm", text: "常青小本本全文" }),
          badge(`${formatInt(pinnedChars)} chars`, "badge-mono")
        ),
        el(
          "div",
          { className: "flex items-center gap-1" },
          evergreenCopyBtn,
          evergreenToggleBtn
        )
      ),
      evergreenBody
    );

    nbCol.appendChild(evergreenCard);
    if (typeof window !== "undefined" && typeof window.requestAnimationFrame === "function") {
      window.requestAnimationFrame(syncEvergreenFade);
    }

    if (!entries.length) {
      nbCol.appendChild(el("div", { className: "empty-state", text: "小本本暂无条目。" }));
    } else {
      for (const entry of entries) {
        const revs = Array.isArray(entry.revisions) ? entry.revisions : [];
        const revBox = el("div", { className: "timeline mt-2", hidden: true });
        for (const r of revs) {
          revBox.appendChild(
            el(
              "div",
              { className: "timeline-item" },
              el("div", { className: "text-xs muted mono mb-1", text: `${r.id || "rev"} · ${formatTimestamp(r.created_at)} ${r.reason ? `(${r.reason})` : ""}` }),
              el("div", { className: "text-xs secondary", style: { whiteSpace: "pre-wrap" }, text: truncateText(r.content || "", 260) })
            )
          );
        }

        const revBtn = revs.length
          ? el("button", {
              type: "button",
              className: "btn btn-sm btn-ghost",
              "aria-expanded": "false",
              text: `修订历史 (${revs.length}) ▼`,
              onClick: () => {
                revBox.hidden = !revBox.hidden;
                revBtn.setAttribute("aria-expanded", revBox.hidden ? "false" : "true");
                revBtn.textContent = revBox.hidden ? `修订历史 (${revs.length}) ▼` : `收起修订 ▲`;
              },
            })
          : null;

        nbCol.appendChild(
          el(
            "div",
            { className: "card card-compact flex-col gap-2" },
            el(
              "div",
              { className: "flex items-center justify-between gap-2 flex-wrap" },
              el(
                "div",
                { className: "flex items-center gap-2 flex-wrap" },
                badge(entry.section || "manual_memo", "badge-accent"),
                entry.pinned ? badge("PINNED", "badge-ok") : null,
                el("strong", { text: entry.title || entry.original_heading || entry.id })
              ),
              revBtn
            ),
            el("div", { className: "result-content text-sm", text: entry.content || "" }),
            el(
              "div",
              { className: "flex items-center justify-between flex-wrap gap-2 text-xs muted" },
              el("div", { className: "flex flex-wrap gap-1" }, ...(entry.tags || []).map((t) => badge(`#${t}`, ""))),
              el("span", { className: "mono", text: `updated ${formatTimestamp(entry.updated_at)}` })
            ),
            revBox
          )
        );
      }
    }

    // Right: Markdown Notes Docs (safely rendered as textContent, zero XSS!)
    const noteCats = Array.isArray(notesData.categories) ? notesData.categories : [];
    const notesCatSel = el(
      "select",
      {
        id: "exp-notes-category",
        className: "select",
        onChange: e => {
          if (e.target.closest(".filter-sheet")) return;
          state.notes.category = notesCatSel.value;
          saveExplorerPrefs(state);
        },
      },
      el("option", { value: "", text: "全部分类" }),
      ...noteCats.map((cat) =>
        el("option", { value: cat, text: cat, selected: state.notes.category === cat })
      )
    );
    if (state.notes.category && noteCats.includes(state.notes.category)) {
      notesCatSel.value = state.notes.category;
    }
    const notesTagInp = el("input", {
      id: "exp-notes-tag",
      type: "text",
      className: "input mono",
      value: state.notes.tag,
      placeholder: "标签筛选...",
    });
    const notesQInp = el("input", {
      id: "exp-notes-q",
      type: "text",
      className: "input",
      value: state.notes.q,
      placeholder: "搜索笔记标题或正文...",
    });

    const notesCol = el(
      "div",
      { className: "card flex-col gap-3" },
      el(
        "div",
        { className: "section-header", style: { marginBottom: "0" } },
        el("h4", { className: "section-title" }, "分类笔记", el("span", { className: "section-subtitle", text: `${notes.length} 篇 Markdown 文档` }))
      ),
      searchFilterBar(
        {
          className: "filter-bar filter-bar--compact",
          onSubmit: (e) => {
            e.preventDefault();
            state.notes.category = notesCatSel.value;
            state.notes.tag = notesTagInp.value.trim();
            state.notes.q = notesQInp.value.trim();
            state.notes.selectedSlug = null;
            saveExplorerPrefs(state);
            loadCurrent();
          },
        },
        el("div", { className: "field-group" }, el("label", { for: "exp-notes-category", className: "field-label", text: "分类" }), notesCatSel),
        el("div", { className: "field-group" }, el("label", { for: "exp-notes-tag", className: "field-label", text: "标签" }), notesTagInp),
        el("div", { className: "field-group grow" }, el("label", { for: "exp-notes-q", className: "field-label", text: "搜索" }), notesQInp),
        el("button", { type: "submit", className: "btn btn-sm btn-primary", text: "筛选" })
      )
    );

    if (!notes.length) {
      notesCol.appendChild(el("div", { className: "empty-state", text: "暂无分类笔记文档。" }));
    } else {
      const selectedSlug = state.notes.selectedSlug || notes[0].slug;
      state.notes.selectedSlug = selectedSlug;
      const readerBox = el("div", { className: "flex-col gap-2" });

      const renderSelectedNote = (doc) => {
        clear(readerBox);
        if (!doc) return;
        const noteTags = Array.isArray(doc.tags) ? doc.tags : [];
        readerBox.appendChild(
          el(
            "div",
            { className: "flex items-center justify-between flex-wrap gap-2" },
            el("div", { className: "flex items-center gap-2 flex-wrap" }, badge(doc.category || "general", "badge-info"), el("strong", { text: doc.title || doc.slug })),
            el("span", { className: "mono text-xs muted", text: `slug: ${doc.slug} · ${formatTimestamp(doc.updated_at)}` })
          )
        );
        if (noteTags.length) {
          readerBox.appendChild(
            el("div", { className: "flex flex-wrap gap-1" }, ...noteTags.map((t) => badge(`#${t}`, "")))
          );
        }
        readerBox.appendChild(el("pre", { className: "note-preview", text: doc.content || "(空文档)" }));
      };

      const pills = el("div", { className: "pill-group" });
      for (const doc of notes) {
        const pill = el("button", {
          type: "button",
          className: `pill-toggle ${doc.slug === selectedSlug ? "active" : ""}`,
          "aria-pressed": doc.slug === selectedSlug ? "true" : "false",
          text: `${doc.title || doc.slug} [${doc.category || "general"}]`,
          onClick: () => {
            state.notes.selectedSlug = doc.slug;
            for (const b of pills.querySelectorAll(".pill-toggle")) {
              b.classList.remove("active");
              b.setAttribute("aria-pressed", "false");
            }
            pill.classList.add("active");
            pill.setAttribute("aria-pressed", "true");
            renderSelectedNote(doc);
          },
        });
        pills.appendChild(pill);
      }

      notesCol.appendChild(pills);
      notesCol.appendChild(readerBox);
      renderSelectedNote(notes.find((n) => n.slug === selectedSlug) || notes[0]);
    }

    container.appendChild(el("div", { className: "grid-2" }, nbCol, notesCol));
  }

  /* ---------- Sub-tab 5: Self, Zone 1 Sessions & Zone 0 World ---------- */
  async function renderSessionsWorldTab(req) {
    const [selfData, sessData, worldData, pubExpData] = await Promise.all([
      api
        .get(
          "/api/self/facts",
          {
            tier: state.self.tier || undefined,
            domain_scope: state.self.domain_scope || undefined,
            source: state.self.source || undefined,
            limit: state.self.limit,
          },
          { signal: req.signal }
        )
        .catch(() => ({ available: false, stats: {}, items: [], total: 0 })),
      api.get("/api/explore/sessions", { q: state.sessions.q }, { signal: req.signal }),
      api.get(
        "/api/explore/world",
        {
          include_settled: state.world.include_settled ? "true" : "false",
          limit: state.world.limit,
        },
        { signal: req.signal }
      ),
      api
        .get("/api/world/experiences", { limit: state.world.limit }, { signal: req.signal })
        .catch(() => ({ available: false, stats: {}, items: [], total: 0 })),
    ]);
    if (req.isStale()) return;

    clear(container);
    state.sessions.selectedScope = null;
    state.sessions.detailQ = "";

    // Top Domain View Filter Strip inside Explorer
    const domainTabs = [
      { id: "all", label: "全部视图" },
      { id: "self", label: "Self 自身记忆" },
      { id: "sessions", label: "Zone 1 会话记忆" },
      { id: "world", label: "Zone 0 公共世界" },
    ];
    const domainBar = el("div", {
      className: "pill-group mb-4",
      role: "group",
      "aria-label": "多区列表筛选",
    });

    // Self Memory Section (+ cross-join Zone 0 Public Lens by lineage_id)
    const selfStats = selfData?.stats || {};
    const selfItems = Array.isArray(selfData?.items) ? selfData.items : [];
    const publicExperiences =
      Array.isArray(pubExpData?.items) && pubExpData.items.length
        ? pubExpData.items
        : Array.isArray(worldData.public_experiences)
          ? worldData.public_experiences
          : [];
    const pubByLineage = new Map();
    for (const pe of publicExperiences) {
      const lid = String(pe?.lineage_id || "").trim();
      if (lid && !pubByLineage.has(lid)) pubByLineage.set(lid, pe);
    }
    const resolveSelfPublicLens = (sf) => {
      const lid = String(sf?.lineage_id || "").trim();
      const matched = lid ? pubByLineage.get(lid) : null;
      const summary = String(sf?.public_summary || matched?.summary || matched?.text || "").trim();
      const hasPublic = Boolean(sf?.has_public_lens || summary);
      return { hasPublic, summary };
    };
    const selfPublicRowCount = selfItems.reduce(
      (acc, sf) => acc + (resolveSelfPublicLens(sf).hasPublic ? 1 : 0),
      0
    );
    const selfTotalCount = Number(selfStats.self_facts_count ?? selfItems.length);
    const selfPublicDisplayCount = Number.isFinite(Number(selfStats.self_with_public_lens))
      ? Number(selfStats.self_with_public_lens)
      : selfPublicRowCount;
    const selfTierSel = el(
      "select",
      {
        id: "exp-self-tier",
        className: "select select-sm",
        "aria-label": "按 Self 可见层级筛选",
        onChange: () => {
          state.self.tier = pickAllowed(selfTierSel.value, VALID_SELF_TIERS, "");
          loadCurrent();
        },
      },
      el("option", { value: "", text: "全部层级" }),
      el("option", { value: "self_personal", text: "个人经历 (self_personal)" }),
      el("option", { value: "self_social", text: "场域社交 (self_social)" })
    );
    selfTierSel.value = state.self.tier;

    const selfDomainInp = el("input", {
      id: "exp-self-domain",
      className: "input session-search-input",
      "aria-label": "按 domain_scope 筛选",
      value: state.self.domain_scope,
      placeholder: "domain_scope (如 minecraft:server:main)...",
    });
    const selfSourceInp = el("input", {
      id: "exp-self-source",
      className: "input",
      style: { maxWidth: "140px" },
      "aria-label": "按 source 筛选",
      value: state.self.source,
      placeholder: "source...",
    });

    const selfCard = el(
      "div",
      { className: "card mb-4" },
      el(
        "div",
        { className: "section-header" },
        el(
          "div",
          { className: "flex items-center gap-2 flex-wrap" },
          el("h4", { className: "section-title" }, "Self · 自身记忆 (self.sqlite3)"),
          badge(
            `自身记忆 ${formatInt(selfTotalCount)} 条 · 其中 ${formatInt(selfPublicDisplayCount)} 条具备公开切面`,
            "badge-self-zone badge-mono"
          ),
          badge(`个人经历: ${formatInt(selfStats.self_personal_count ?? 0)}`, "badge-self-personal badge-mono"),
          badge(`场域社交: ${formatInt(selfStats.self_social_count ?? 0)}`, "badge-self-social badge-mono"),
          badge(`原事件: ${formatInt(selfStats.self_events_count ?? 0)}`, "badge-mono")
        ),
        el(
          "form",
          {
            className: "session-search-form",
            onSubmit: (e) => {
              e.preventDefault();
              state.self.domain_scope = selfDomainInp.value.trim();
              state.self.source = selfSourceInp.value.trim();
              loadCurrent();
            },
          },
          selfTierSel,
          selfDomainInp,
          selfSourceInp,
          el("button", { type: "submit", className: "btn btn-sm", text: "筛选" })
        )
      )
    );

    if (!selfItems.length) {
      selfCard.appendChild(
        el("div", {
          className: "empty-state",
          text:
            state.self.tier || state.self.domain_scope || state.self.source
              ? "未找到匹配当前条件的 Self 自身记忆。"
              : "暂无 Self 自身记忆记录（个人经历与场域社交记忆将独立存放于 self.sqlite3）。",
        })
      );
    } else {
      const sTbody = el("tbody");
      for (const sf of selfItems) {
        const isSocial = sf.visibility_tier === "self_social";
        const pubLens = resolveSelfPublicLens(sf);
        const tr = el("tr");
        tr.appendChild(
          el(
            "td",
            null,
            el("div", { className: "font-semibold text-sm", text: sf.topic || sf.id }),
            el("div", { className: "text-xs secondary mt-1", text: truncateText(sf.text || "", 150) })
          )
        );
        tr.appendChild(
          el(
            "td",
            null,
            el(
              "div",
              { className: "flex flex-wrap gap-1" },
              badge(isSocial ? "场域社交" : "个人经历", isSocial ? "badge-self-social" : "badge-self-personal"),
              sf.domain_scope ? badge(sf.domain_scope, "badge-mono") : null
            )
          )
        );
        tr.appendChild(
          el(
            "td",
            null,
            pubLens.hasPublic
              ? pubLens.summary
                ? el(
                    "details",
                    { className: "self-public-expand" },
                    el(
                      "summary",
                      { title: pubLens.summary },
                      badge("🌐 可公开", "badge-ok")
                    ),
                    el("div", { className: "self-public-summary-box", text: pubLens.summary })
                  )
                : badge("🌐 可公开", "badge-ok")
              : badge("🔒 仅自身", "badge-mono")
          )
        );
        tr.appendChild(
          el(
            "td",
            { className: "mono text-xs" },
            el("div", { text: sf.source || "self" }),
            sf.lineage_id ? el("div", { className: "muted", text: `lineage:${truncateText(sf.lineage_id, 16)}` }) : null
          )
        );
        tr.appendChild(el("td", { className: "mono text-xs muted", text: formatTimestamp(sf.updated_at || sf.created_at) }));
        sTbody.appendChild(tr);
      }
      selfCard.appendChild(
        el(
          "div",
          { className: "table-wrap" },
          el(
            "table",
            { className: "data-table table-compact" },
            el(
              "thead",
              null,
              el(
                "tr",
                null,
                el("th", { text: "主题与内容" }),
                el("th", { text: "层级 / domain_scope" }),
                el("th", { text: "公开切面" }),
                el("th", { text: "来源 / Lineage" }),
                el("th", { text: "更新时间" })
              )
            ),
            sTbody
          )
        )
      );
    }

    // Zone 1 Sessions Section
    const sItems = Array.isArray(sessData.items) ? sessData.items : [];
    const sSum = sessData.summary || {};
    const detailSlot = el("div", { className: "mt-3" });

    const sessSearchInp = el("input", {
      id: "exp-sessions-q",
      "aria-label": "按 scope 或名称筛选会话",
      className: "input session-search-input",
      value: state.sessions.q,
      placeholder: "按 scope 或名称筛选 (QQ / Telegram / 群 / 私聊)...",
    });

    const sessCard = el(
      "div",
      { className: "card mb-4" },
      el(
        "div",
        { className: "section-header" },
        el(
          "div",
          { className: "flex items-center gap-2 flex-wrap" },
          el("h4", { className: "section-title" }, "Zone 1 · 独立会话存储 Sessions"),
          badge(`会话库: ${formatInt(sSum.count ?? sItems.length)}`, "badge-info badge-mono"),
          badge(`DualMemory: ${formatInt(sSum.total_dual_entries)}`, "badge-mono"),
          badge(
            `失败切片: ${formatInt(sSum.total_failed_slices)}`,
            (sSum.total_failed_slices || 0) > 0 ? "badge-error" : "badge-ok"
          ),
          badge(
            `待确认切片: ${formatInt(sSum.total_unconfirmed_slices)}`,
            (sSum.total_unconfirmed_slices || 0) > 0 ? "badge-warn" : "badge-ok"
          )
        ),
        el(
          "form",
          {
            className: "session-search-form",
            onSubmit: (e) => {
              e.preventDefault();
              state.sessions.q = sessSearchInp.value.trim();
              loadCurrent();
            },
          },
          sessSearchInp,
          el("button", { type: "submit", className: "btn btn-sm", text: "搜索" })
        )
      )
    );

    if (!sItems.length) {
      sessCard.appendChild(
        el("div", {
          className: "empty-state",
          text: state.sessions.q
            ? `未找到匹配 “${state.sessions.q}” 的 Zone 1 独立会话。`
            : "暂无 Zone 1 独立会话库记录（存在独立会话时可点击行查看条目时间线、检索与原始 JSON）。",
        })
      );
    } else {
      const tbody = el("tbody");
      const clearRowSelection = () => {
        for (const rowEl of tbody.querySelectorAll("tr")) {
          rowEl.classList.remove("selected");
        }
      };
      for (const s of sItems) {
        const failed = Number(s.archive_failed_slices) || 0;
        const unconf = Number(s.archive_unconfirmed_slices) || 0;
        const tr = el("tr", {
          className: "clickable",
          tabindex: "0",
          dataset: { scope: s.scope || "" },
        });
        const openSession = () => {
          clearRowSelection();
          tr.classList.add("selected");
          const nextQuery = state.sessions.selectedScope === s.scope ? state.sessions.detailQ : "";
          inspectSessionDetail(s.scope, detailSlot, {
            query: nextQuery,
            onClose: clearRowSelection,
          });
        };
        tr.addEventListener("click", openSession);
        tr.addEventListener("keydown", makeRowKeydownHandler(openSession));
        tr.appendChild(
          el(
            "td",
            { className: "cell-break" },
            el(
              "div",
              { className: "flex items-center gap-1 flex-wrap" },
              el("strong", { className: "text-sm", text: s.display_label || s.scope || s.scope_hash }),
              s.session_kind
                ? badge(s.session_kind === "private" ? "私聊" : "群聊", s.session_kind === "private" ? "badge-accent" : "badge-info")
                : null,
              s.archived_owner_legacy ? badge("归档旧私有", "badge-warn") : null
            ),
            el("div", { className: "mono text-xs muted", text: s.scope || s.scope_hash })
          )
        );
        tr.appendChild(
          el(
            "td",
            null,
            el(
              "div",
              { className: "flex flex-wrap gap-1" },
              badge(s.enabled ? "Enabled" : "Disabled", s.enabled ? "badge-ok" : "badge-warn"),
              badge(s.ready ? "Ready" : "Init", s.ready ? "badge-info" : "")
            )
          )
        );
        tr.appendChild(el("td", { className: "mono text-xs", text: `E${s.epoch ?? 0}/V${s.version ?? 0}` }));
        tr.appendChild(
          el(
            "td",
            { className: "mono text-xs" },
            el("div", { text: `${formatInt(s.dual_entries_count)} 条` }),
            el("div", { className: "muted", text: `${formatInt(s.dual_chars)} chars` })
          )
        );
        tr.appendChild(
          el(
            "td",
            null,
            el(
              "div",
              { className: "flex flex-wrap gap-1" },
              badge(`failed: ${failed}`, failed > 0 ? "badge-error badge-mono" : "badge-mono"),
              badge(`unconfirmed: ${unconf}`, unconf > 0 ? "badge-warn badge-mono" : "badge-mono")
            )
          )
        );
        tbody.appendChild(tr);
      }

      sessCard.appendChild(
        el(
          "div",
          { className: "table-wrap" },
          el(
            "table",
            { className: "data-table table-compact" },
            el(
              "thead",
              null,
              el(
                "tr",
                null,
                el("th", { text: "会话 Scope (点击行只读检视)" }),
                el("th", { text: "状态" }),
                el("th", { text: "Epoch/Ver" }),
                el("th", { text: "DualMemory" }),
                el("th", { text: "归档切片健康度" })
              )
            ),
            tbody
          )
        )
      );
      sessCard.appendChild(detailSlot);
    }

    // Zone 0 Public World Section
    const wStats = worldData.stats || {};
    const ledger = Array.isArray(worldData.ledger) ? worldData.ledger : [];
    const interactions = Array.isArray(worldData.interactions) ? worldData.interactions : [];
    const shares = Array.isArray(worldData.shares) ? worldData.shares : [];
    const worldEvents = Array.isArray(worldData.world_events) ? worldData.world_events : [];

    const worldTableSlot = el("div", { className: "mt-3" });
    const worldSections = [
      { id: "experiences", label: `公开经历 (${publicExperiences.length})`, rows: publicExperiences },
      { id: "ledger", label: `公共事件账本 (${ledger.length})`, rows: ledger },
      { id: "interactions", label: `公共交互 (${interactions.length})`, rows: interactions },
      { id: "shares", label: `群组待分享 (${shares.length})`, rows: shares },
      { id: "world_events", label: `世界事件 (${worldEvents.length})`, rows: worldEvents },
    ];

    const worldPills = el("div", {
      className: "pill-group",
      role: "group",
      "aria-label": "公共世界存储分区",
    });
    const renderWorldSection = (secId, persist = false) => {
      state.world.section = pickAllowed(secId, VALID_WORLD_SECTIONS, "ledger");
      if (persist) saveExplorerPrefs(state);
      for (const b of worldPills.querySelectorAll(".pill-toggle")) {
        const active = b.dataset.sec === state.world.section;
        b.classList.toggle("active", active);
        b.setAttribute("aria-pressed", active ? "true" : "false");
      }
      clear(worldTableSlot);
      const sec = worldSections.find((x) => x.id === state.world.section) || worldSections[0];
      if (!sec.rows.length) {
        worldTableSlot.appendChild(el("div", { className: "empty-state", text: `Zone 0 · ${sec.label} 当前为空。` }));
        return;
      }
      const cols = [];
      for (const r of sec.rows) {
        if (r && typeof r === "object") {
          for (const k of Object.keys(r)) {
            if (!cols.includes(k)) cols.push(k);
          }
        }
      }
      const tbody = el("tbody");
      for (const row of sec.rows) {
        const tr = el("tr");
        for (const col of cols) {
          const val = row?.[col];
          let text;
          if (val === null || val === undefined) text = "--";
          else if (col.endsWith("_at") || col === "created") text = formatTimestamp(val);
          else if (typeof val === "object") text = truncateText(JSON.stringify(val), 110);
          else text = truncateText(String(val), 110);
          tr.appendChild(el("td", { className: "text-xs mono", text }));
        }
        tbody.appendChild(tr);
      }
      worldTableSlot.appendChild(
        el(
          "div",
          { className: "table-wrap" },
          el(
            "table",
            { className: "data-table" },
            el("thead", null, el("tr", null, ...cols.map((c) => el("th", { className: "mono", text: c })))),
            tbody
          )
        )
      );
    };

    for (const sec of worldSections) {
      worldPills.appendChild(
        el("button", {
          type: "button",
          className: `pill-toggle ${state.world.section === sec.id ? "active" : ""}`,
          "aria-pressed": state.world.section === sec.id ? "true" : "false",
          dataset: { sec: sec.id },
          text: sec.label,
          onClick: () => renderWorldSection(sec.id, true),
        })
      );
    }

    const settledChk = el("input", {
      id: "exp-world-include-settled",
      type: "checkbox",
      checked: state.world.include_settled,
      onChange: () => {
        state.world.include_settled = Boolean(settledChk.checked);
        saveExplorerPrefs(state);
        loadCurrent();
      },
    });
    settledChk.checked = state.world.include_settled;

    const worldLimitSel = el(
      "select",
      {
        id: "exp-world-limit",
        className: "select",
        onChange: () => {
          state.world.limit = pickAllowedWorldLimit(worldLimitSel.value, 50);
          saveExplorerPrefs(state);
          loadCurrent();
        },
      },
      ...VALID_WORLD_LIMITS.map((n) =>
        el("option", { value: String(n), text: `${n} 条`, selected: state.world.limit === n })
      )
    );
    worldLimitSel.value = String(state.world.limit);

    const worldControls = el(
      "div",
      { className: "world-controls" },
      el(
        "label",
        { for: "exp-world-include-settled", className: "check-toggle" },
        settledChk,
        el("span", { text: "包含已结算" })
      ),
      el(
        "div",
        { className: "world-limit-field" },
        el("label", { for: "exp-world-limit", className: "field-label", text: "条数上限" }),
        worldLimitSel
      )
    );

    const worldCard = el(
      "div",
      { className: "card" },
      el(
        "div",
        { className: "section-header" },
        el(
          "div",
          { className: "flex items-center gap-2 flex-wrap" },
          el("h4", { className: "section-title" }, "Zone 0 · 公共世界存储 World (只读)"),
          badge(`公开经历: ${formatInt(wStats.public_experiences_count ?? publicExperiences.length)}`, "badge-ok badge-mono"),
          badge(`Pending Ledger: ${formatInt(wStats.public_ledger_pending)}`, "badge-mono"),
          badge(`Interactions: ${formatInt(wStats.public_interactions_count)}`, "badge-mono"),
          badge(`Group Shares: ${formatInt(wStats.group_pending_shares)}`, "badge-mono"),
          badge(`World Events: ${formatInt(wStats.world_events_count)}`, "badge-mono")
        ),
        worldControls
      ),
      worldPills,
      worldTableSlot
    );

    const syncDomainVisibility = (viewId) => {
      state.multiDomainView = pickAllowed(viewId, VALID_MULTI_DOMAIN_VIEWS, "all");
      for (const b of domainBar.querySelectorAll(".pill-toggle")) {
        const active = b.dataset.domain === state.multiDomainView;
        b.classList.toggle("active", active);
        b.setAttribute("aria-pressed", active ? "true" : "false");
      }
      selfCard.hidden = state.multiDomainView !== "all" && state.multiDomainView !== "self";
      sessCard.hidden = state.multiDomainView !== "all" && state.multiDomainView !== "sessions";
      worldCard.hidden = state.multiDomainView !== "all" && state.multiDomainView !== "world";
    };

    for (const dt of domainTabs) {
      domainBar.appendChild(
        el("button", {
          type: "button",
          className: `pill-toggle ${state.multiDomainView === dt.id ? "active" : ""}`,
          "aria-pressed": state.multiDomainView === dt.id ? "true" : "false",
          dataset: { domain: dt.id },
          text: dt.label,
          onClick: () => syncDomainVisibility(dt.id),
        })
      );
    }

    renderWorldSection(state.world.section, false);
    syncDomainVisibility(state.multiDomainView);
    container.appendChild(domainBar);
    container.appendChild(selfCard);
    container.appendChild(sessCard);
    container.appendChild(worldCard);
  }

  async function inspectSessionDetail(scope, targetSlot, { query = "", onClose = null } = {}) {
    const safeQ = String(query || "").trim().slice(0, SESSION_DETAIL_QUERY_MAX);
    state.sessions.selectedScope = scope;
    state.sessions.detailQ = safeQ;

    const req = sessionDetailReq.begin();
    clear(targetSlot);
    targetSlot.appendChild(
      el(
        "div",
        { className: "loading-box" },
        el("span", { className: "spinner" }),
        safeQ ? `正在会话 ${scope} 中检索 “${safeQ}”...` : `加载会话 ${scope} 只读明细...`
      )
    );
    try {
      const detail = await api.get(
        "/api/explore/sessions/detail",
        { scope, q: safeQ },
        { signal: req.signal }
      );
      if (req.isStale()) return;
      clear(targetSlot);
      targetSlot.appendChild(
        buildSessionDetailCard({
          scope,
          detail,
          query: safeQ,
          onSearch: (nextQ) => inspectSessionDetail(scope, targetSlot, { query: nextQ, onClose }),
          onClose: () => {
            sessionDetailReq.cancel();
            state.sessions.selectedScope = null;
            state.sessions.detailQ = "";
            clear(targetSlot);
            if (typeof onClose === "function") onClose();
          },
        })
      );
    } catch (err) {
      if (req.isStale() || isAbortError(err)) return;
      clear(targetSlot);
      targetSlot.appendChild(
        el(
          "div",
          { className: "alert alert-error text-xs items-center justify-between flex-wrap" },
          el("span", { text: `读取会话详情失败：${err.message}` }),
          el("button", {
            type: "button",
            className: "btn btn-sm",
            text: "重试",
            onClick: () => inspectSessionDetail(scope, targetSlot, { query: safeQ, onClose }),
          })
        )
      );
    }
  }

  /* ---------- Sub-tab 6: Workspaces V2 Explorer ---------- */
  async function renderWorkspacesTab(req) {
    const st = state.workspaces;
    const data = await api.get(
      "/api/explore/workspaces",
      {
        workspace_id: st.workspace_id || undefined,
        kind: st.kind || undefined,
        harness: st.harness || undefined,
        q: st.q || undefined,
        include_superseded: st.include_superseded ? "true" : "false",
        limit: st.limit,
        offset: st.offset,
      },
      { signal: req.signal }
    );
    if (req.isStale()) return;

    clear(container);
    const workspaces = Array.isArray(data.workspaces) ? data.workspaces : [];
    const entries = Array.isArray(data.entries) ? data.entries : [];
    const totalEntries = Number(data.total_entries) || 0;

    // 1. Workspace Overview Cards Grid
    const totalActiveAll = workspaces.reduce((acc, w) => acc + (Number(w.active_count) || 0), 0);
    const totalSemAll = workspaces.reduce((acc, w) => acc + (Number(w.semantic_vector_count) || 0), 0);
    const totalDbBytes = workspaces.reduce((acc, w) => acc + (Number(w.db_bytes) || 0), 0);
    const allVecRatio = totalActiveAll > 0 ? totalSemAll / totalActiveAll : 1;

    const wsGrid = el("div", { className: "ws-card-grid" });
    wsGrid.appendChild(
      el(
        "button",
        {
          type: "button",
          className: `ws-summary-card ${!st.workspace_id ? "active" : ""}`,
          "aria-pressed": !st.workspace_id ? "true" : "false",
          onClick: () => {
            if (!st.workspace_id) return;
            st.workspace_id = "";
            st.offset = 0;
            loadCurrent();
          },
        },
        el(
          "div",
          { className: "flex items-center justify-between gap-2 w-full" },
          el("strong", { className: "text-sm", text: "全部工作区" }),
          badge(`${formatInt(workspaces.length)} 库`, "badge-accent badge-mono")
        ),
        el(
          "div",
          { className: "flex flex-wrap gap-1 mt-1" },
          badge(`活跃 ${formatInt(totalActiveAll)}`, "badge-ok badge-mono"),
          badge(`语义向量 ${formatPct(allVecRatio, 0)}`, allVecRatio >= 0.9 ? "badge-ok badge-mono" : "badge-warn badge-mono"),
          badge(formatBytes(totalDbBytes), "badge-mono")
        )
      )
    );

    for (const ws of workspaces) {
      const wsId = String(ws.workspace_id || "");
      const activeCnt = Number(ws.active_count) || 0;
      const totalCnt = Number(ws.entries_count) || activeCnt;
      const semCnt = Number(ws.semantic_vector_count) || 0;
      const vecRatio = activeCnt > 0 ? semCnt / activeCnt : 1;
      const isSel = st.workspace_id === wsId;
      const kb = ws.kinds_breakdown && typeof ws.kinds_breakdown === "object" ? ws.kinds_breakdown : {};
      const kbBadges = Object.entries(kb)
        .slice(0, 4)
        .map(([kName, kCnt]) => badge(`${kName}:${kCnt}`, "badge-mono"));

      wsGrid.appendChild(
        el(
          "button",
          {
            type: "button",
            className: `ws-summary-card ${isSel ? "active" : ""}`,
            "aria-pressed": isSel ? "true" : "false",
            title: wsId,
            onClick: () => {
              st.workspace_id = isSel ? "" : wsId;
              st.offset = 0;
              loadCurrent();
            },
          },
          el(
            "div",
            { className: "flex items-center justify-between gap-2 w-full" },
            el("strong", { className: "mono text-xs truncate", text: wsId }),
            badge(`#${ws.cursor ?? 0}`, "badge-mono", "Workspace Cursor")
          ),
          el(
            "div",
            { className: "flex flex-wrap gap-1" },
            badge(`活跃 ${formatInt(activeCnt)}/${formatInt(totalCnt)}`, "badge-ok badge-mono"),
            badge(`语义 ${formatPct(vecRatio, 0)}`, vecRatio >= 0.9 ? "badge-ok badge-mono" : "badge-warn badge-mono"),
            badge(formatBytes(ws.db_bytes), "badge-mono")
          ),
          kbBadges.length > 0 ? el("div", { className: "flex flex-wrap gap-1" }, ...kbBadges) : null,
          ws.updated_at
            ? el("div", { className: "text-xs muted mono", text: `更新: ${formatRelativeTime(ws.updated_at)}` })
            : null
        )
      );
    }

    // 2. Filter Bar
    const wsSel = el(
      "select",
      { id: "exp-ws-id", className: "select mono" },
      el("option", { value: "", text: "全部工作区 (All)" }),
      ...workspaces.map((w) =>
        el("option", {
          value: String(w.workspace_id || ""),
          text: String(w.workspace_id || ""),
          selected: st.workspace_id === String(w.workspace_id || ""),
        })
      )
    );
    wsSel.value = st.workspace_id;

    const kindSel = el(
      "select",
      { id: "exp-ws-kind", className: "select mono" },
      ...VALID_WORKSPACE_KINDS.map((k) =>
        el("option", {
          value: k,
          text: k || "全部类型 (All Kinds)",
          selected: st.kind === k,
        })
      )
    );
    kindSel.value = st.kind;

    const harnessInp = el("input", {
      id: "exp-ws-harness",
      type: "text",
      className: "input mono",
      value: st.harness,
      placeholder: "如 codex / antigravity...",
    });

    const qInp = el("input", {
      id: "exp-ws-q",
      type: "text",
      className: "input",
      value: st.q,
      placeholder: "搜索卡片、路径或提交记录",
    });

    const supChk = el("input", {
      id: "exp-ws-superseded",
      type: "checkbox",
      checked: Boolean(st.include_superseded),
    });

    const applyFilter = () => {
      st.workspace_id = wsSel.value;
      st.kind = pickAllowed(kindSel.value, VALID_WORKSPACE_KINDS, "");
      st.harness = harnessInp.value.trim();
      st.q = qInp.value.trim();
      st.include_superseded = Boolean(supChk.checked);
      st.offset = 0;
      loadCurrent();
    };

    supChk.addEventListener("change", () => {
      if (!supChk.closest(".filter-sheet")) applyFilter();
    });

    const filterForm = searchFilterBar(
      {
        className: "filter-bar card card-compact",
        onSubmit: (e) => {
          e.preventDefault();
          applyFilter();
        },
      },
      el("div", { className: "field-group" }, el("label", { for: "exp-ws-id", className: "field-label", text: "工作区" }), wsSel),
      el("div", { className: "field-group" }, el("label", { for: "exp-ws-kind", className: "field-label", text: "卡片类型" }), kindSel),
      el("div", { className: "field-group" }, el("label", { for: "exp-ws-harness", className: "field-label", text: "Harness" }), harnessInp),
      el("div", { className: "field-group grow" }, el("label", { for: "exp-ws-q", className: "field-label", text: "全文筛选" }), qInp),
      el(
        "label",
        { className: "check-toggle", for: "exp-ws-superseded", style: { alignSelf: "center" } },
        supChk,
        el("span", { text: "含已替代卡片" })
      ),
      el("button", { type: "submit", className: "btn btn-primary", text: "筛选" })
    );

    container.appendChild(wsGrid);
    container.appendChild(filterForm);

    if (!entries.length) {
      container.appendChild(
        el(
          "div",
          { className: "empty-state" },
          workspaces.length === 0
            ? "还没有工作区记录。"
            : "当前筛选条件下无匹配的 Workspace 记忆卡片。"
        )
      );
      return;
    }

    const listWrap = el("div", { className: "flex-col gap-3" });
    for (const entry of entries) {
      const kind = String(entry.kind || "note");
      const kindBadgeCls =
        kind === "decision"
          ? "badge-accent"
          : kind === "architecture"
            ? "badge-info"
            : kind === "pitfall"
              ? "badge-warn"
              : kind === "handoff"
                ? "badge-violet"
                : "badge-mono";
      const isSup = Boolean(entry.superseded_by);
      const files = Array.isArray(entry.files) ? entry.files : [];
      const tags = Array.isArray(entry.tags) ? entry.tags : [];
      const commitSha = String(entry.commit_sha || "").trim();
      const bodyText = String(entry.body || "").trim();

      listWrap.appendChild(
        el(
          "article",
          { className: "card card-compact flex-col gap-2" },
          el(
            "div",
            { className: "flex items-center justify-between flex-wrap gap-2" },
            el(
              "div",
              { className: "flex items-center gap-1 flex-wrap" },
              badge(isSup ? "SUPERSEDED" : "ACTIVE", isSup ? "badge-error" : "badge-ok"),
              badge(kind, kindBadgeCls),
              entry.harness ? badge(`harness:${entry.harness}`, "badge-mono") : null,
              badge(`vec:${entry.vector_kind || "legacy_hash"}`, statusToBadgeClass(entry.vector_kind)),
              entry.workspace_id ? badge(entry.workspace_id, "badge-mono") : null,
              commitSha
                ? badge(`commit:${commitSha.slice(0, 12)}`, "badge-info badge-mono", commitSha)
                : null
            ),
            el(
              "span",
              { className: "text-xs muted mono" },
              `#${entry.seq ?? "?"} · ${formatTimestamp(entry.updated_at)} · ${entry.id || ""}`
            )
          ),
          el("div", { style: { fontWeight: "650", fontSize: "14.5px" }, text: entry.summary || "(无摘要)" }),
          bodyText ? el("div", { className: "ws-entry-body", text: bodyText }) : null,
          isSup
            ? el("div", { className: "text-xs muted mono", text: `已被新卡片替代 → ${entry.superseded_by}` })
            : null,
          files.length > 0
            ? el(
                "div",
                { className: "flex flex-wrap items-center gap-1" },
                el("span", { className: "text-xs muted", text: "关联文件:" }),
                ...files.map((fp) => el("span", { className: "ws-file-chip", text: String(fp) }))
              )
            : null,
          tags.length > 0
            ? el("div", { className: "flex flex-wrap gap-1" }, ...tags.map((t) => badge(`#${t}`, "")))
            : null
        )
      );
    }

    container.appendChild(listWrap);
    container.appendChild(
      buildPagination({
        total: totalEntries,
        limit: st.limit,
        offset: st.offset,
        onChange: (nextOffset) => {
          st.offset = nextOffset;
          loadCurrent();
        },
      })
    );
  }

  /* ---------- Sub-tab 7: Entity Bi-Temporal Evolution Timeline ---------- */
  async function renderTimelineTab(req) {
    const st = state.timeline;
    const entityQuery = String(st.entity || "").trim();

    let data = null;
    if (entityQuery) {
      data = await api.get(
        "/api/explore/entities/timeline",
        {
          entity: entityQuery,
          include_evidence: "true",
          limit: st.limit,
        },
        { signal: req.signal }
      );
      if (req.isStale()) return;
    }

    clear(container);

    const entityInp = el("input", {
      id: "exp-timeline-entity",
      type: "text",
      className: "input mono",
      value: entityQuery,
      placeholder: "例如 DX4600 或 Hermes",
    });

    const quickEntities = ["DX4600", "Hermes", "Antigravity", "hakimi-memory", "hakimi-surf"];
    const quickPills = el(
      "div",
      { className: "pill-group" },
      ...quickEntities.map((name) =>
        el("button", {
          type: "button",
          className: `pill-toggle ${entityQuery.toLowerCase() === name.toLowerCase() ? "active" : ""}`,
          text: `@${name}`,
          onClick: () => {
            st.entity = name;
            loadCurrent();
          },
        })
      )
    );

    const searchForm = el(
      "form",
      {
        className: "filter-bar card card-compact",
        onSubmit: (e) => {
          e.preventDefault();
          const val = entityInp.value.trim().replace(/^@+/, "");
          if (!val) {
            showToast("请输入要查询的实体名称", "warn", 2200);
            return;
          }
          st.entity = val;
          loadCurrent();
        },
      },
      el(
        "div",
        { className: "field-group grow" },
        el("label", { for: "exp-timeline-entity", className: "field-label", text: "实体名称或别名" }),
        entityInp
      ),
      el("div", { className: "field-group" }, el("span", { className: "field-label", text: "常用实体" }), quickPills),
      el("button", { type: "submit", className: "btn btn-primary", text: "查看时间线" })
    );

    container.appendChild(searchForm);

    if (!data) {
      container.appendChild(
        el("div", { className: "empty-state", text: "输入名称或选择一个常用实体，查看相关事实的变化记录。" })
      );
      return;
    }

    const items = Array.isArray(data.items) ? data.items : [];
    const chains = Array.isArray(data.chains) ? data.chains : [];
    const aliases = Array.isArray(data.matched_aliases) ? data.matched_aliases : [];

    // Summary Strip
    const summaryCard = el(
      "div",
      { className: "timeline-summary card card-compact mb-3 flex items-center justify-between flex-wrap gap-2" },
      el(
        "div",
        { className: "flex items-center gap-2 flex-wrap" },
        badge(`实体 @${data.entity || entityQuery}`, "badge-accent"),
        ...aliases
          .filter((a) => String(a).toLowerCase() !== String(data.entity || "").toLowerCase())
          .map((a) => badge(`别名 ${a}`, "badge-mono"))
      ),
      el(
        "div",
        { className: "flex items-center gap-2 flex-wrap" },
        badge(`现行 ${formatInt(data.active_count ?? 0)}`, "badge-ok badge-mono"),
        badge(`已替代 ${formatInt(data.historical_count ?? 0)}`, "badge-info badge-mono"),
        badge(`演化链 ${formatInt(chains.length)}`, "badge-violet badge-mono"),
        badge(`共 ${formatInt(data.total ?? items.length)} 条`, "badge-mono")
      )
    );
    container.appendChild(summaryCard);

    if (!items.length) {
      container.appendChild(
        el("div", { className: "empty-state", text: `未找到与实体 “${entityQuery}” 关联的语义事实演化记录。` })
      );
      return;
    }

    // Evolution Chains Overview
    if (chains.length > 0) {
      const chainsSection = el(
        "div",
        { className: "card card-compact mb-3 flex-col gap-2" },
        el(
          "div",
          { className: "section-header", style: { marginBottom: "0" } },
          el(
            "h4",
            { className: "section-title" },
            `事实演化链（${formatInt(chains.length)}）`
          )
        ),
        el(
          "div",
          { className: "timeline-chains-grid" },
          ...chains.map((ch) => {
            const fids = Array.isArray(ch.fact_ids) ? ch.fact_ids : [];
            return el(
              "div",
              { className: "timeline-chain-card" },
              el(
                "div",
                { className: "flex items-center justify-between gap-2 flex-wrap" },
                badge(ch.is_active ? "现行" : "已替代", ch.is_active ? "badge-ok" : "badge-error"),
                badge(`${formatInt(ch.step_count ?? fids.length)} 步演化`, "badge-violet badge-mono")
              ),
              el("div", { className: "text-xs muted mono", text: `链 ID  ${ch.chain_id || "--"}` }),
              el("div", { className: "text-xs mono", text: `最新节点  ${ch.head_fact_id || "--"}` }),
              el(
                "div",
                { className: "text-xs mono secondary", style: { wordBreak: "break-all" } },
                fids.join(" → ")
              )
            );
          })
        )
      );
      container.appendChild(chainsSection);
    }

    // Chronological Bi-Temporal Steps
    const timelineList = el("div", { className: "timeline" });
    for (const item of items) {
      const tStatus = factTemporalStatus(item);
      const isSup = tStatus === "superseded" || item.is_active === false || Boolean(item.superseded_by);
      const stepCls = isSup ? "timeline-step-superseded" : "timeline-step-active";
      const evIds = Array.isArray(item.evidence_event_ids) ? item.evidence_event_ids : [];
      const evEvents = Array.isArray(item.evidence_events) ? item.evidence_events : [];
      const preds = Array.isArray(item.supersedes_ids) ? item.supersedes_ids : [];
      const ents = Array.isArray(item.entities) ? item.entities : [];
      const tags = Array.isArray(item.tags) ? item.tags : [];

      const windowStr = `${formatTimestamp(item.valid_from)} → ${
        item.valid_until ? formatTimestamp(item.valid_until) : "∞ (现行有效)"
      }`;

      timelineList.appendChild(
        el(
          "div",
          { className: `timeline-item ${stepCls} flex-col gap-2`, dataset: { factId: item.id || "" } },
          el(
            "div",
            { className: "flex items-center justify-between flex-wrap gap-2" },
            el(
              "div",
              { className: "flex items-center gap-1 flex-wrap" },
              badge(isSup ? "已替代" : "现行", isSup ? "badge-error" : "badge-ok"),
              badge(item.category || "fact", "badge-info"),
              badge(`热度 ${item.heat ?? 1}`, "badge-mono"),
              preds.length > 0 ? badge(`← 承接 ${preds.join(", ")}`, "badge-mono") : null,
              item.superseded_by ? badge(`已被取代 → ${item.superseded_by}`, "badge-warn badge-mono") : null
            ),
            el("span", { className: "text-xs muted mono", text: item.id || "--" })
          ),
          el("div", { className: "text-xs mono secondary", text: `有效期 ${windowStr}` }),
          el("div", { style: { fontWeight: "650", fontSize: "14.5px" }, text: item.topic || "(无主题)" }),
          el("div", { className: "text-sm", style: { whiteSpace: "pre-wrap" }, text: item.text || "--" }),
          tags.length || ents.length
            ? el(
                "div",
                { className: "flex flex-wrap gap-1 items-center" },
                ...tags.map((t) => badge(`#${t}`, "")),
                ...ents.map((entName) =>
                  el("button", {
                    type: "button",
                    className: "badge badge-warn entity-jump-chip",
                    title: `切换到 @${entName} 时间线`,
                    text: `@${entName}`,
                    onClick: () => jumpToEntityTimeline(entName),
                  })
                )
              )
            : null,
          el(
            "div",
            { className: "flex flex-wrap items-center gap-2" },
            el("span", { className: "text-xs muted", text: "Layer 0 原话证据:" }),
            ...(evIds.length > 0
              ? evIds.map((eid) => evidenceChip(eid, onOpenEvidence))
              : evEvents.length > 0
                ? evEvents.map((ev) => evidenceChip(ev.id, onOpenEvidence))
                : [el("span", { className: "text-xs muted", text: "无绑定证据 ID" })]),
            el("button", {
              type: "button",
              className: "btn btn-xs btn-ghost",
              text: "在事实图谱中查看 →",
              onClick: () => jumpToFact(item.id),
            })
          )
        )
      );
    }

    container.appendChild(timelineList);
  }

  /* ---------- Sub-tab 8: Fact Triage Inbox ---------- */
  async function renderTriageTab(req) {
    const st = state.triage;
    const data = await api.get(
      "/api/triage/candidates",
      {
        status: st.status,
        category: st.category || undefined,
        q: st.q || undefined,
        include_evidence: "true",
        limit: st.limit,
        offset: st.offset,
      },
      { signal: req.signal }
    );
    if (req.isStale()) return;

    clear(container);
    const items = Array.isArray(data.items) ? data.items : [];
    const total = Number(data.total) || 0;
    const countsByStatus =
      data.counts_by_status && typeof data.counts_by_status === "object" ? data.counts_by_status : {};
    const countsByCategory =
      data.counts_by_category && typeof data.counts_by_category === "object"
        ? data.counts_by_category
        : {};

    const statusOptions = [
      { val: "pending", label: `待审阅 Pending (${formatInt(countsByStatus.pending ?? (st.status === "pending" ? total : 0))})` },
      { val: "approved", label: `已采纳 Approved (${formatInt(countsByStatus.approved ?? (st.status === "approved" ? total : 0))})` },
      { val: "skipped", label: `已跳过 Skipped (${formatInt(countsByStatus.skipped ?? (st.status === "skipped" ? total : 0))})` },
    ];

    const statusPills = el(
      "div",
      { className: "pill-group", role: "group", "aria-label": "候选事实状态过滤" },
      ...statusOptions.map((opt) =>
        el("button", {
          type: "button",
          className: `pill-toggle ${st.status === opt.val ? "active" : ""}`,
          "aria-pressed": st.status === opt.val ? "true" : "false",
          text: opt.label,
          onClick: () => {
            if (st.status === opt.val) return;
            st.status = pickAllowed(opt.val, VALID_TRIAGE_STATUSES, "pending");
            st.offset = 0;
            loadCurrent();
          },
        })
      )
    );

    const extraCats = Object.keys(countsByCategory).filter(
      (c) => c && !CORE_TRIAGE_CATEGORIES.includes(c)
    );
    const allCats = [...CORE_TRIAGE_CATEGORIES, ...extraCats];
    const totalCatCount = Object.values(countsByCategory).reduce(
      (acc, v) => acc + (Number(v) || 0),
      0
    );

    const catPills = el(
      "div",
      { className: "pill-group", role: "group", "aria-label": "候选事实分类过滤" },
      el("button", {
        type: "button",
        className: `pill-toggle ${!st.category ? "active" : ""}`,
        "aria-pressed": !st.category ? "true" : "false",
        text: `全部 (${formatInt(totalCatCount || total)})`,
        onClick: () => {
          if (!st.category) return;
          st.category = "";
          st.offset = 0;
          loadCurrent();
        },
      }),
      ...allCats.map((cat) =>
        el("button", {
          type: "button",
          className: `pill-toggle ${st.category === cat ? "active" : ""}`,
          "aria-pressed": st.category === cat ? "true" : "false",
          text: `${cat} (${formatInt(countsByCategory[cat] ?? 0)})`,
          onClick: () => {
            st.category = st.category === cat ? "" : cat;
            st.offset = 0;
            loadCurrent();
          },
        })
      )
    );

    const qInp = el("input", {
      id: "exp-triage-q",
      type: "text",
      className: "input",
      value: st.q,
      placeholder: "搜索候选主题、正文、实体或批次...",
    });

    const pagePendingIds = items
      .filter((it) => (it.status || st.status) === "pending")
      .map((it) => String(it.id || it.candidate_id || ""))
      .filter(Boolean);

    const batchApproveBtn = el("button", {
      type: "button",
      className: "btn btn-primary btn-sm",
      disabled: pagePendingIds.length === 0,
      text: `批量采纳本页 (${formatInt(pagePendingIds.length)})`,
      onClick: async () => {
        if (!pagePendingIds.length) return;
        batchApproveBtn.disabled = true;
        batchApproveBtn.textContent = "批量采纳中...";
        try {
          const res = await api.post("/api/triage/candidates/batch-decide", {
            candidate_ids: pagePendingIds,
            action: "approve",
          });
          showToast(
            `已批量采纳 ${formatInt(res.approved ?? res.updated ?? pagePendingIds.length)} 条候选事实`,
            "ok",
            3600
          );
          if (typeof onDataMutated === "function") onDataMutated();
          await loadCurrent();
        } catch (err) {
          showToast(`批量采纳失败：${err.message}`, "error", 4800);
          batchApproveBtn.disabled = false;
          batchApproveBtn.textContent = `批量采纳本页 (${formatInt(pagePendingIds.length)})`;
        }
      },
    });

    const toolbarCard = el(
      "div",
      { className: "card card-compact mb-3 flex-col gap-2" },
      el(
        "div",
        { className: "triage-toolbar" },
        statusPills,
        batchApproveBtn
      ),
      catPills,
      el(
        "form",
        {
          className: "filter-bar filter-bar--compact",
          style: { marginBottom: "0" },
          onSubmit: (e) => {
            e.preventDefault();
            st.q = qInp.value.trim();
            st.offset = 0;
            loadCurrent();
          },
        },
        el("div", { className: "field-group grow" }, el("label", { for: "exp-triage-q", className: "field-label", text: "关键词检索" }), qInp),
        el("button", { type: "submit", className: "btn btn-sm btn-primary", text: "筛选" }),
        st.q
          ? el("button", {
              type: "button",
              className: "btn btn-sm btn-ghost",
              text: "清除",
              onClick: () => {
                st.q = "";
                st.offset = 0;
                loadCurrent();
              },
            })
          : null
      )
    );

    container.appendChild(toolbarCard);

    if (!items.length) {
      container.appendChild(
        el(
          "div",
          { className: "empty-state" },
          st.status === "pending"
            ? "当前收件箱无待审阅候选事实（可通过 scripts/import_triage_candidates.py 或 POST /api/triage/candidates/import 导入）。"
            : `当前分类下无 ${st.status} 状态的候选事实记录。`
        )
      );
      return;
    }

    const listWrap = el("div", { className: "flex-col gap-3" });
    items.forEach((cand, idx) => {
      const cid = String(cand.id || cand.candidate_id || "");
      const candStatus = String(cand.status || st.status || "pending");
      const dupId = cand.duplicate_fact_id ? String(cand.duplicate_fact_id) : "";
      const warnings = Array.isArray(cand.evidence_warnings) ? cand.evidence_warnings : [];
      const evIds = Array.isArray(cand.evidence_event_ids) ? cand.evidence_event_ids : [];
      const evEvents = Array.isArray(cand.evidence_events) ? cand.evidence_events : [];
      const tags = Array.isArray(cand.tags) ? cand.tags : [];
      const ents = Array.isArray(cand.entities) ? cand.entities : [];
      const hasWarn = Boolean(dupId) || warnings.length > 0;

      const formatWarningText = (w) => {
        if (typeof w === "string") return w;
        if (w && typeof w === "object") {
          return String(w.detail || w.message || w.warning || w.kind || JSON.stringify(w));
        }
        return String(w);
      };

      const runDecision = async (action, triggerBtn) => {
        if (!cid) return;
        const buttons = cardEl.querySelectorAll(".triage-action-btn");
        buttons.forEach((b) => {
          b.disabled = true;
        });
        const origText = triggerBtn.textContent;
        triggerBtn.textContent = "处理中...";
        try {
          const res = await api.post(
            `/api/triage/candidates/${encodeURIComponent(cid)}/decide`,
            { action }
          );
          const actionLabel =
            action === "approve"
              ? `已采纳并晋升为正式事实 (${res.promoted_fact_id || res.fact_id || "OK"})`
              : action === "skip"
                ? "已标记跳过"
                : "已重置回待审阅";
          showToast(`${cid}: ${actionLabel}`, "ok", 3200);
          if (typeof onDataMutated === "function") onDataMutated();
          await loadCurrent();
        } catch (err) {
          showToast(`操作失败：${err.message}`, "error", 4800);
          buttons.forEach((b) => {
            b.disabled = false;
          });
          triggerBtn.textContent = origText;
        }
      };

      const approveBtn = el("button", {
        type: "button",
        className: "btn btn-primary btn-sm triage-action-btn",
        disabled: candStatus === "approved",
        text: "✓ 采纳",
        onClick: () => runDecision("approve", approveBtn),
      });
      const skipBtn = el("button", {
        type: "button",
        className: "btn btn-sm triage-action-btn",
        disabled: candStatus === "skipped",
        text: "✕ 跳过",
        onClick: () => runDecision("skip", skipBtn),
      });
      const resetBtn = el("button", {
        type: "button",
        className: "btn btn-ghost btn-sm triage-action-btn",
        disabled: candStatus === "pending",
        text: "↺ 重置",
        onClick: () => runDecision("reset", resetBtn),
      });

      // Inline Collapsible Original Dialogue Evidence Preview
      const collapseId = `triage-ev-preview-${idx}`;
      const previewPanel = el("div", {
        id: collapseId,
        className: "triage-evidence-panel flex-col gap-2 mt-2",
        hidden: true,
      });
      for (const ev of evEvents) {
        const dlg = ev.dialogue || {};
        const uTxt = String(dlg.user || "");
        const aTxt = String(dlg.assistant || "");
        const amends = Array.isArray(ev.amendments) ? ev.amendments : [];
        previewPanel.appendChild(
          el(
            "div",
            { className: "flex-col gap-1" },
            el(
              "div",
              { className: "flex items-center justify-between flex-wrap gap-2" },
              el(
                "div",
                { className: "flex items-center gap-1" },
                evidenceChip(ev.id, onOpenEvidence),
                badge(ev.source_badge || ev.source_client || "L0", "badge-mono"),
                amends.length > 0 ? badge(`修订 ×${amends.length}`, "badge-warn") : null
              ),
              el("span", { className: "text-xs muted mono", text: ev.timestamp || formatTimestamp(ev.timestamp_utc) })
            ),
            uTxt
              ? el(
                  "div",
                  { className: "dialogue-turn user" },
                  el("div", { className: "dialogue-speaker" }, el("span", { style: { color: "var(--sky)" }, text: "BOISER" })),
                  el("div", { className: "dialogue-text text-xs", text: truncateText(uTxt, 360) })
                )
              : null,
            aTxt
              ? el(
                  "div",
                  { className: "dialogue-turn assistant" },
                  el("div", { className: "dialogue-speaker" }, el("span", { style: { color: "var(--violet)" }, text: "哈基米" })),
                  el("div", { className: "dialogue-text text-xs", text: truncateText(aTxt, 360) })
                )
              : null,
            ...amends.map((am) =>
              el(
                "div",
                { className: "triage-warning-banner" },
                `[${am.kind || "note"}] ${am.content || ""}`
              )
            )
          )
        );
      }

      let previewOpen = false;
      const previewToggleBtn =
        evEvents.length > 0
          ? el("button", {
              type: "button",
              className: "btn btn-xs btn-ghost",
              "aria-expanded": "false",
              "aria-controls": collapseId,
              text: `展开原话对话预览 (${evEvents.length}) ▼`,
              onClick: () => {
                previewOpen = !previewOpen;
                previewPanel.hidden = !previewOpen;
                previewToggleBtn.setAttribute("aria-expanded", previewOpen ? "true" : "false");
                previewToggleBtn.textContent = previewOpen
                  ? `收起原话对话预览 (${evEvents.length}) ▲`
                  : `展开原话对话预览 (${evEvents.length}) ▼`;
              },
            })
          : null;

      const cardEl = el(
        "article",
        { className: `card card-compact triage-card ${hasWarn ? "triage-card--warn" : ""} flex-col gap-2` },
        el(
          "div",
          { className: "flex items-center justify-between flex-wrap gap-2" },
          el(
            "div",
            { className: "flex items-center gap-1 flex-wrap" },
            badge(candStatus.toUpperCase(), candStatus === "approved" ? "badge-ok" : candStatus === "skipped" ? "badge-error" : "badge-warn"),
            badge(cand.category || "fact", "badge-accent"),
            cand.batch_id ? badge(`batch:${cand.batch_id}`, "badge-mono") : null,
            cand.source ? badge(cand.source, "badge-mono") : null,
            cand.promoted_fact_id ? badge(`已晋升 → ${cand.promoted_fact_id}`, "badge-ok badge-mono") : null,
            dupId ? badge(`⚠ 疑似重复活跃事实: ${dupId}`, "badge-warn") : null,
            warnings.length > 0 ? badge(`⚠ 证据/修订告警 ×${warnings.length}`, "badge-error") : null
          ),
          el("div", { className: "flex items-center gap-1" }, approveBtn, skipBtn, resetBtn)
        ),
        warnings.length > 0
          ? el(
              "div",
              { className: "flex-col gap-1" },
              ...warnings.map((w) =>
                el("div", { className: "triage-warning-banner", text: `告警: ${formatWarningText(w)}` })
              )
            )
          : null,
        el("div", { style: { fontWeight: "650", fontSize: "14.5px" }, text: cand.topic || "(无主题)" }),
        el("div", { className: "text-sm", style: { whiteSpace: "pre-wrap" }, text: cand.text || "--" }),
        tags.length || ents.length
          ? el(
              "div",
              { className: "flex flex-wrap gap-1 items-center" },
              ...tags.map((t) => badge(`#${t}`, "")),
              ...ents.map((entName) =>
                el("button", {
                  type: "button",
                  className: "badge badge-warn entity-jump-chip",
                  title: `查看实体 @${entName} 演化时间线`,
                  text: `@${entName} →`,
                  onClick: () => jumpToEntityTimeline(entName),
                })
              )
            )
          : null,
        el(
          "div",
          { className: "flex items-center justify-between flex-wrap gap-2" },
          el(
            "div",
            { className: "flex flex-wrap items-center gap-1" },
            el("span", { className: "text-xs muted", text: "原话证据:" }),
            ...(evIds.length > 0
              ? evIds.map((eid) => evidenceChip(eid, onOpenEvidence))
              : evEvents.length > 0
                ? evEvents.map((ev) => evidenceChip(ev.id, onOpenEvidence))
                : [el("span", { className: "text-xs muted", text: "无" })]),
            previewToggleBtn
          ),
          el(
            "span",
            { className: "text-xs muted mono" },
            `${cid} · valid_from: ${formatTimestamp(cand.valid_from ?? cand.created_at)}`
          )
        ),
        evEvents.length > 0 ? previewPanel : null
      );

      listWrap.appendChild(cardEl);
    });

    container.appendChild(listWrap);
    container.appendChild(
      buildPagination({
        total,
        limit: st.limit,
        offset: st.offset,
        onChange: (nextOffset) => {
          st.offset = nextOffset;
          loadCurrent();
        },
      })
    );
  }

  function reset() {
    tabReq.cancel();
    factGraphReq.cancel();
    sessionDetailReq.cancel();
    activeSubtab = "events";
    const prefs = loadExplorerPrefs();
    state.events = {
      source: "",
      archive_state: prefs.events.archive_state,
      tag: "",
      q: "",
      order: prefs.events.order,
      limit: prefs.events.limit,
      offset: 0,
    };
    state.facts = {
      status: prefs.facts.status,
      category: prefs.facts.category,
      tag: "",
      entity: "",
      q: "",
      limit: prefs.facts.limit,
      offset: 0,
      selectedId: null,
      openDetail: false,
    };
    state.episodes = { month: "", tag: "", q: "", limit: prefs.episodes.limit, offset: 0 };
    state.notebook = { section: prefs.notebook.section, tag: "", q: "" };
    state.notes = { category: prefs.notes.category, tag: "", q: "", selectedSlug: null };
    state.workspaces = {
      workspace_id: "",
      kind: "",
      harness: "",
      q: "",
      include_superseded: false,
      limit: 30,
      offset: 0,
    };
    state.timeline = { entity: "DX4600", limit: 100 };
    state.triage = { status: "pending", category: "", q: "", limit: 25, offset: 0 };
    state.sessions = { q: "", selectedScope: null, detailQ: "" };
    state.world = {
      section: prefs.world.section,
      include_settled: prefs.world.include_settled,
      limit: prefs.world.limit,
    };
    syncSubtabButtons();
    container?.querySelector(".filter-sheet[open]")?.close();
    clear(container);
  }

  return { loadCurrent, switchSubtab, jumpToFact, jumpToEntityTimeline, getActiveSubtab, reset };
}

function parseOptionalActivityMs(value) {
  if (value === null || value === undefined || value === "") return null;
  if (typeof value === "number") {
    if (!Number.isFinite(value) || value <= 0) return null;
    return value > 1e12 ? value : value * 1000;
  }
  if (typeof value === "string") {
    const trimmed = value.trim();
    if (!trimmed) return null;
    if (/^\d+(\.\d+)?$/.test(trimmed)) {
      const n = Number(trimmed);
      if (!Number.isFinite(n) || n <= 0) return null;
      return n > 1e12 ? n : n * 1000;
    }
    const ms = Date.parse(trimmed);
    return Number.isFinite(ms) && ms > 0 ? ms : null;
  }
  return null;
}

function extractSessionLastActivity(detail, entries, coldSlices) {
  let bestMs = null;
  const consider = (val) => {
    const ms = parseOptionalActivityMs(val);
    if (ms !== null && (bestMs === null || ms > bestMs)) {
      bestMs = ms;
    }
  };

  consider(detail?.last_activity);
  consider(detail?.updated_at);
  consider(detail?.mirror?.last_success);

  for (const entry of entries) {
    if (!entry || typeof entry !== "object") continue;
    consider(entry.updated_at);
    consider(entry.updated);
    consider(entry.created_at);
    consider(entry.created);
    consider(entry.timestamp);
    consider(entry.ts);
  }

  for (const slice of coldSlices) {
    if (!slice || typeof slice !== "object") continue;
    consider(slice.updated_at);
    consider(slice.created_at);
    consider(slice.created);
    consider(slice.timestamp);
  }

  return bestMs;
}

function buildSessionEntryItem(entry) {
  const kind = String(entry?.kind || "entry").toLowerCase();
  const isProfile = kind === "profile";
  const isChronicle = kind === "chronicle";
  const kindBadge = isProfile
    ? badge("PROFILE", "badge-info")
    : isChronicle
      ? badge("CHRONICLE", "badge-violet")
      : badge(kind.toUpperCase(), "");

  const tags = Array.isArray(entry?.tags) ? entry.tags : [];
  const evSeqs = Array.isArray(entry?.evidence_seqs) ? entry.evidence_seqs : [];
  const metaParts = [];
  if (entry?.id) metaParts.push(String(entry.id));
  if (entry?.source_seq !== undefined && entry?.source_seq !== null) {
    metaParts.push(`seq #${entry.source_seq}`);
  }
  if (evSeqs.length) {
    metaParts.push(`seqs: ${evSeqs.map((s) => `#${s}`).join(", ")}`);
  }
  const entryTs =
    entry?.updated_at ?? entry?.updated ?? entry?.created_at ?? entry?.created ?? entry?.timestamp;
  if (entryTs) {
    metaParts.push(formatTimestamp(entryTs));
  }
  if (entry?.expires && Number(entry.expires) > 0) {
    metaParts.push(`到期 ${formatTimestamp(entry.expires)}`);
  }

  const bodyText =
    typeof entry?.text === "string" && entry.text.length > 0
      ? entry.text
      : entry?.deleted
        ? "(已软删除)"
        : "(空)";

  return el(
    "div",
    { className: "timeline-item" },
    el(
      "div",
      { className: "flex items-center justify-between flex-wrap gap-2 mb-1" },
      el(
        "div",
        { className: "flex items-center flex-wrap gap-1" },
        kindBadge,
        entry?.slot ? badge(entry.slot, "badge-mono") : null,
        entry?.category ? badge(entry.category, "badge-accent") : null,
        entry?.member_id ? badge(`@${entry.member_id}`, "badge-warn badge-mono") : null,
        entry?.heat !== undefined && entry?.heat !== null
          ? badge(`heat:${entry.heat}`, "badge-mono")
          : null,
        entry?.locked ? badge("LOCKED", "badge-warn") : null,
        entry?.deleted ? badge("DELETED", "badge-error") : null
      ),
      el("span", { className: "text-xs muted mono", text: metaParts.join(" · ") || "--" })
    ),
    entry?.topic ? el("div", { className: "text-sm", style: { fontWeight: "600" }, text: String(entry.topic) }) : null,
    el("div", { className: "text-sm secondary mt-1 cell-wrap", style: { whiteSpace: "pre-wrap" }, text: bodyText }),
    tags.length
      ? el("div", { className: "flex flex-wrap gap-1 mt-2" }, ...tags.map((t) => badge(`#${t}`, "")))
      : null
  );
}

function buildColdSliceItem(slice) {
  const sid = slice?.id || slice?.slice_id || "slice";
  const status = slice?.status || "cold";
  const created = slice?.created_at ?? slice?.created ?? slice?.timestamp;
  const msgCount = Array.isArray(slice?.messages) ? slice.messages.length : slice?.message_count;
  const summary =
    slice?.summary ||
    slice?.text ||
    (Array.isArray(slice?.messages)
      ? slice.messages
          .slice(0, 3)
          .map((m) => `${m?.role || "msg"}: ${truncateText(m?.text || m?.content || "", 80)}`)
          .join("\n")
      : "");

  return el(
    "div",
    { className: "timeline-item" },
    el(
      "div",
      { className: "flex items-center justify-between flex-wrap gap-2 mb-1" },
      el(
        "div",
        { className: "flex items-center flex-wrap gap-1" },
        badge("SLICE", "badge-accent"),
        badge(String(status), statusToBadgeClass(status)),
        msgCount !== undefined && msgCount !== null
          ? badge(`${formatInt(msgCount)} msgs`, "badge-mono")
          : null
      ),
      el("span", {
        className: "text-xs muted mono",
        text: [String(sid), created ? formatTimestamp(created) : null].filter(Boolean).join(" · "),
      })
    ),
    summary
      ? el("div", { className: "text-sm secondary cell-wrap", style: { whiteSpace: "pre-wrap" }, text: String(summary) })
      : null
  );
}

function buildSessionDetailCard({ scope, detail, query, onSearch, onClose }) {
  const entries = Array.isArray(detail?.entries) ? detail.entries : [];
  const coldSlices = Array.isArray(detail?.cold_history_slices)
    ? detail.cold_history_slices
    : Array.isArray(detail?.slices)
      ? detail.slices
      : [];
  const jobs = detail?.jobs && typeof detail.jobs === "object" ? detail.jobs : {};
  const jobPairs = Object.entries(jobs);
  const jobTotal = jobPairs.reduce((acc, [, v]) => acc + (Number(v) || 0), 0);

  let profileCount = 0;
  let chronicleCount = 0;
  for (const e of entries) {
    const k = String(e?.kind || "").toLowerCase();
    if (k === "profile") profileCount += 1;
    else if (k === "chronicle") chronicleCount += 1;
  }

  const lastActivityMs = extractSessionLastActivity(detail, entries, coldSlices);
  const lastActivityText = lastActivityMs !== null ? formatTimestamp(lastActivityMs) : "暂无记录";

  const detailQInp = el("input", {
    id: "exp-session-detail-q",
    type: "text",
    maxlength: String(SESSION_DETAIL_QUERY_MAX),
    className: "input",
    value: query,
    placeholder: "按条目 ID 或内容检索 (≤200 字符)...",
  });

  const searchForm = el(
    "form",
    {
      className: "filter-bar filter-bar--compact",
      onSubmit: (e) => {
        e.preventDefault();
        onSearch(detailQInp.value.trim().slice(0, SESSION_DETAIL_QUERY_MAX));
      },
    },
    el(
      "div",
      { className: "field-group grow" },
      el("label", { for: "exp-session-detail-q", className: "field-label", text: "检索会话条目 (q)" }),
      detailQInp
    ),
    el("button", { type: "submit", className: "btn btn-sm btn-primary", text: "搜索" }),
    query
      ? el("button", {
          type: "button",
          className: "btn btn-sm btn-ghost",
          text: "清除",
          onClick: () => onSearch(""),
        })
      : null
  );

  // Timeline section
  const timelineWrap = el("div", { className: "flex-col gap-2" });
  timelineWrap.appendChild(
    el(
      "div",
      { className: "flex items-center justify-between flex-wrap gap-2" },
      el(
        "strong",
        {
          className: "text-sm",
          text: `条目时间线 (${formatInt(entries.length)}${coldSlices.length ? ` · 冷切片 ${formatInt(coldSlices.length)}` : ""})`,
        }
      ),
      query ? badge(`q: ${truncateText(query, 40)}`, "badge-info badge-mono") : null
    )
  );

  if (!entries.length && !coldSlices.length) {
    timelineWrap.appendChild(
      el("div", {
        className: "empty-state",
        text: query
          ? `未找到匹配 “${query}” 的会话条目。`
          : "该会话暂无 DualMemory 条目或冷历史切片。",
      })
    );
  } else {
    if (entries.length) {
      const timeline = el("div", { className: "timeline" });
      for (const entry of entries) {
        timeline.appendChild(buildSessionEntryItem(entry));
      }
      timelineWrap.appendChild(timeline);
    }
    if (coldSlices.length) {
      timelineWrap.appendChild(
        el("div", { className: "text-xs muted mt-2", text: `冷历史切片 (${formatInt(coldSlices.length)})` })
      );
      const sliceTimeline = el("div", { className: "timeline" });
      for (const slice of coldSlices) {
        sliceTimeline.appendChild(buildColdSliceItem(slice));
      }
      timelineWrap.appendChild(sliceTimeline);
    }
  }

  // Collapsible Raw JSON fallback
  const rawJsonId = "exp-session-raw-json";
  const rawPre = el("pre", {
    id: rawJsonId,
    className: "note-preview mt-2",
    hidden: true,
    text: JSON.stringify(detail, null, 2),
  });
  const rawToggleBtn = el("button", {
    type: "button",
    className: "btn btn-sm btn-ghost",
    "aria-expanded": "false",
    "aria-controls": rawJsonId,
    text: "原始 JSON ▼",
    onClick: () => {
      rawPre.hidden = !rawPre.hidden;
      rawToggleBtn.setAttribute("aria-expanded", rawPre.hidden ? "false" : "true");
      rawToggleBtn.textContent = rawPre.hidden ? "原始 JSON ▼" : "收起原始 JSON ▲";
    },
  });

  const jobBadgesRow = jobPairs.length
    ? el(
        "div",
        { className: "flex flex-wrap items-center gap-1" },
        el("span", { className: "text-xs muted", text: "切片队列:" }),
        ...jobPairs.map(([stName, cnt]) => {
          const cls =
            stName === "failed"
              ? "badge-error badge-mono"
              : stName === "unconfirmed"
                ? "badge-warn badge-mono"
                : stName === "done"
                  ? "badge-ok badge-mono"
                  : "badge-mono";
          return badge(`${stName}: ${formatInt(cnt)}`, cls);
        })
      )
    : null;

  return el(
    "div",
    { className: "card card-compact flex-col gap-3" },
    el(
      "div",
      { className: "flex items-center justify-between flex-wrap gap-2" },
      el(
        "div",
        { className: "flex items-center flex-wrap gap-2" },
        el("strong", { className: "mono text-xs cell-break", text: detail?.scope || scope }),
        badge(detail?.enabled === false ? "Disabled" : "Enabled", detail?.enabled === false ? "badge-warn" : "badge-ok"),
        badge(detail?.ready ? "Ready" : "Init", detail?.ready ? "badge-info" : ""),
        badge(`E${detail?.epoch ?? 0}/V${detail?.version ?? 0}`, "badge-mono"),
        detail?.mirror_enabled ? badge("Mirror ON", "badge-accent") : null
      ),
      el("button", {
        type: "button",
        className: "btn btn-sm btn-ghost",
        text: "关闭预览",
        onClick: onClose,
      })
    ),
    el(
      "div",
      { className: "breakdown-grid" },
      kvCell("条目总数", formatInt(entries.length), { stacked: true }),
      kvCell("画像 / 编年", `${formatInt(profileCount)} / ${formatInt(chronicleCount)}`, { stacked: true }),
      kvCell("切片任务", formatInt(jobTotal), { stacked: true }),
      coldSlices.length > 0 ? kvCell("冷历史切片", formatInt(coldSlices.length), { stacked: true }) : null,
      kvCell("最近活动", lastActivityText, { stacked: true })
    ),
    jobBadgesRow,
    detail?.mirror?.last_error
      ? el("div", { className: "alert alert-warn text-xs", text: `Mirror 最近错误：${detail.mirror.last_error}` })
      : null,
    searchForm,
    timelineWrap,
    el("div", null, rawToggleBtn, rawPre)
  );
}

function kvCell(k, v, { stacked = false } = {}) {
  const attrs = stacked
    ? {
        className: "breakdown-kv",
        style: {
          flexDirection: "column",
          alignItems: "flex-start",
          justifyContent: "flex-start",
          gap: "var(--space-1)",
          padding: "var(--space-2) var(--space-2_5)",
          minWidth: "0",
        },
      }
    : { className: "breakdown-kv" };
  return el(
    "div",
    attrs,
    el("span", { className: "k", style: stacked ? { whiteSpace: "nowrap" } : null, text: k }),
    el("span", { className: "v", text: String(v ?? "--") })
  );
}

function buildPagination({ total, limit, offset, onChange }) {
  const start = total === 0 ? 0 : offset + 1;
  const end = Math.min(total, offset + limit);
  const prevDisabled = offset <= 0;
  const nextDisabled = offset + limit >= total;

  return el(
    "div",
    { className: "pagination" },
    el("span", { text: `显示 ${start}–${end} / 共 ${formatInt(total)} 条` }),
    el(
      "div",
      { className: "flex gap-2" },
      el("button", {
        type: "button",
        className: "btn btn-sm",
        disabled: prevDisabled,
        text: "上一页",
        onClick: () => onChange(Math.max(0, offset - limit)),
      }),
      el("button", {
        type: "button",
        className: "btn btn-sm",
        disabled: nextDisabled,
        text: "下一页",
        onClick: () => onChange(offset + limit),
      })
    )
  );
}
