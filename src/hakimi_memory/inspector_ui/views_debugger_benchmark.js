/**
 * Hakimi Memory Inspector — Retrieval Debugger & Recall Benchmark Views
 */

import {
  EPISODES,
  RECALL_LAYERS,
  el,
  clear,
  badge,
  createLatestRequest,
  evidenceChip,
  factTemporalStatus,
  formatInt,
  formatMs,
  formatPct,
  formatScore,
  formatTimestamp,
  isAbortError,
  layerLabel,
  showToast,
  statusToBadgeClass,
  temporalBadgeMeta,
  truncateText,
} from "./utils.js";
import {
  renderAblationChart,
  renderScoreBreakdownBar,
  renderTimingBar,
} from "./charts.js";

const DEBUGGER_PREFS_KEY = "hakimi.inspector.debugger.v1";
const ALLOWED_DEBUG_LAYERS = RECALL_LAYERS;
const ALLOWED_EXPAND_HOPS = [0, 1, 2];
const ALLOWED_BENCH_TOPK = [1, 3, 5, 10, 20];

function clampTopK(val, fallback = 10) {
  const n = Number.parseInt(val, 10);
  if (!Number.isFinite(n)) return fallback;
  return Math.max(1, Math.min(50, n));
}

function sanitizeExpandHops(val, fallback = 1) {
  const n = Number.parseInt(val, 10);
  return ALLOWED_EXPAND_HOPS.includes(n) ? n : fallback;
}

function sanitizeBenchTopK(val, fallback = 5) {
  const n = Number.parseInt(val, 10);
  return ALLOWED_BENCH_TOPK.includes(n) ? n : fallback;
}

function sanitizeLayers(rawLayers) {
  if (!Array.isArray(rawLayers)) return [...ALLOWED_DEBUG_LAYERS];
  const seen = new Set();
  const valid = [];
  for (const item of rawLayers) {
    if (typeof item === "string" && ALLOWED_DEBUG_LAYERS.includes(item) && !seen.has(item)) {
      seen.add(item);
      valid.push(item);
    }
  }
  return valid.length ? valid : [...ALLOWED_DEBUG_LAYERS];
}

function loadDebuggerPrefs() {
  const defaults = {
    layers: [...ALLOWED_DEBUG_LAYERS],
    topk: 10,
    ablate: { fts: true, vector: true, graph: true, recency: true },
    expandHops: 1,
    includeSuperseded: false,
    includeRawEvidence: false,
    benchTopK: 5,
  };
  try {
    const rawText = window.localStorage.getItem(DEBUGGER_PREFS_KEY);
    if (!rawText) return defaults;
    const raw = JSON.parse(rawText);
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) return defaults;
    const rawAblate = raw.ablate && typeof raw.ablate === "object" ? raw.ablate : {};
    return {
      layers: sanitizeLayers(raw.layers),
      topk: clampTopK(raw.topk, defaults.topk),
      ablate: {
        fts: rawAblate.fts === undefined ? true : Boolean(rawAblate.fts),
        vector: rawAblate.vector === undefined ? true : Boolean(rawAblate.vector),
        graph: rawAblate.graph === undefined ? true : Boolean(rawAblate.graph),
        recency: rawAblate.recency === undefined ? true : Boolean(rawAblate.recency),
      },
      expandHops: sanitizeExpandHops(raw.expandHops, defaults.expandHops),
      includeSuperseded:
        raw.includeSuperseded === undefined ? defaults.includeSuperseded : Boolean(raw.includeSuperseded),
      includeRawEvidence:
        raw.includeRawEvidence === undefined ? defaults.includeRawEvidence : Boolean(raw.includeRawEvidence),
      benchTopK: sanitizeBenchTopK(raw.benchTopK, defaults.benchTopK),
    };
  } catch {
    return defaults;
  }
}

function updateDebuggerPrefs(patch) {
  const prev = loadDebuggerPrefs();
  const merged = {
    ...prev,
    ...(patch && typeof patch === "object" ? patch : {}),
    ablate: {
      ...prev.ablate,
      ...(patch?.ablate && typeof patch.ablate === "object" ? patch.ablate : {}),
    },
  };
  const payload = {
    layers: sanitizeLayers(merged.layers),
    topk: clampTopK(merged.topk, 10),
    ablate: {
      fts: Boolean(merged.ablate.fts),
      vector: Boolean(merged.ablate.vector),
      graph: Boolean(merged.ablate.graph),
      recency: Boolean(merged.ablate.recency),
    },
    expandHops: sanitizeExpandHops(merged.expandHops, 1),
    includeSuperseded: Boolean(merged.includeSuperseded),
    includeRawEvidence: Boolean(merged.includeRawEvidence),
    benchTopK: sanitizeBenchTopK(merged.benchTopK, 5),
  };
  try {
    window.localStorage.setItem(DEBUGGER_PREFS_KEY, JSON.stringify(payload));
  } catch {
    // Ignore storage quota / privacy mode errors
  }
  return payload;
}

const DEBUG_PRESETS = [
  { label: "核心偏好与规范", query: "BOISER 偏好 规范" },
  { label: "DX4600 部署配置", query: "DX4600 docker 端口" },
  { label: "小本本常青备忘", query: "小本本 原则 契约", layers: ["notebook", "facts"] },
  { label: "跨端原话检索", query: "记忆架构 SQLite", layers: EPISODES ? ["events", "episodes", "facts"] : ["events", "facts"] },
];

/* ==========================================================================
   Retrieval Debugger Tab
   ========================================================================== */

export function createDebuggerController({ api, onOpenEvidence, onJumpToFact }) {
  const form = document.getElementById("debug-search-form");
  const queryInput = document.getElementById("debug-query-input");
  const presetsWrap = document.getElementById("debug-presets");
  const layerPillsWrap = document.getElementById("debug-layer-pills");
  const topkInput = document.getElementById("debug-topk");
  const asOfInput = document.getElementById("debug-as-of");
  const sourceInput = document.getElementById("debug-source");
  const tagInput = document.getElementById("debug-tag");
  const ablateFts = document.getElementById("ablate-fts");
  const ablateVec = document.getElementById("ablate-vector");
  const ablateGraph = document.getElementById("ablate-graph");
  const ablateRecency = document.getElementById("ablate-recency");
  const advToggle = document.getElementById("debug-advanced-toggle");
  const advPanel = document.getElementById("debug-advanced-panel");
  const advSummary = document.getElementById("debug-advanced-summary");
  const advCaret = document.getElementById("debug-advanced-caret");
  const expandHopsSelect = document.getElementById("debug-expand-hops");
  const includeSupersededCb = document.getElementById("debug-include-superseded");
  const includeRawEvidenceCb = document.getElementById("debug-include-raw-evidence");
  const runBtn = document.getElementById("debug-run-btn");
  const analysisBox = document.getElementById("debug-analysis-container");
  const resultsBox = document.getElementById("debug-results-container");

  const searchReq = createLatestRequest();

  function getSelectedLayers() {
    if (!layerPillsWrap) return [...ALLOWED_DEBUG_LAYERS];
    const active = Array.from(layerPillsWrap.querySelectorAll(".pill-toggle.active")).map(
      (b) => b.dataset.layer
    );
    return sanitizeLayers(active);
  }

  function updateAdvancedSummary() {
    if (!advSummary) return;
    const hops = sanitizeExpandHops(expandHopsSelect?.value, 1);
    const parts = [`hops=${hops}`];
    if (includeSupersededCb?.checked) parts.push("含已过时");
    if (includeRawEvidenceCb?.checked) parts.push("含原话证据");
    advSummary.textContent = parts.join(" · ");
  }

  function persistCurrentPrefs() {
    updateDebuggerPrefs({
      layers: getSelectedLayers(),
      topk: clampTopK(topkInput?.value, 10),
      ablate: {
        fts: ablateFts ? Boolean(ablateFts.checked) : true,
        vector: ablateVec ? Boolean(ablateVec.checked) : true,
        graph: ablateGraph ? Boolean(ablateGraph.checked) : true,
        recency: ablateRecency ? Boolean(ablateRecency.checked) : true,
      },
      expandHops: sanitizeExpandHops(expandHopsSelect?.value, 1),
      includeSuperseded: Boolean(includeSupersededCb?.checked),
      includeRawEvidence: Boolean(includeRawEvidenceCb?.checked),
    });
  }

  // Restore enumerated preferences (never restores query, as_of, source, or tag)
  const savedPrefs = loadDebuggerPrefs();
  if (layerPillsWrap) {
    for (const btn of layerPillsWrap.querySelectorAll(".pill-toggle")) {
      btn.classList.toggle("active", savedPrefs.layers.includes(btn.dataset.layer));
    }
  }
  if (topkInput) {
    topkInput.value = String(savedPrefs.topk);
  }
  if (ablateFts) ablateFts.checked = savedPrefs.ablate.fts;
  if (ablateVec) ablateVec.checked = savedPrefs.ablate.vector;
  if (ablateGraph) ablateGraph.checked = savedPrefs.ablate.graph;
  if (ablateRecency) ablateRecency.checked = savedPrefs.ablate.recency;
  if (expandHopsSelect) expandHopsSelect.value = String(savedPrefs.expandHops);
  if (includeSupersededCb) includeSupersededCb.checked = savedPrefs.includeSuperseded;
  if (includeRawEvidenceCb) includeRawEvidenceCb.checked = savedPrefs.includeRawEvidence;
  updateAdvancedSummary();

  if (advToggle && advPanel) {
    advToggle.addEventListener("click", () => {
      const opening = advPanel.hidden;
      advPanel.hidden = !opening;
      advToggle.setAttribute("aria-expanded", opening ? "true" : "false");
      if (advCaret) advCaret.textContent = opening ? "收起 ▲" : "展开 ▼";
    });
  }

  // Render quick presets
  if (presetsWrap) {
    clear(presetsWrap);
    for (const preset of DEBUG_PRESETS) {
      presetsWrap.appendChild(
        el("button", {
          type: "button",
          className: "pill-toggle",
          text: preset.label,
          onClick: () => {
            if (queryInput) queryInput.value = preset.query;
            if (preset.layers && layerPillsWrap) {
              for (const btn of layerPillsWrap.querySelectorAll(".pill-toggle")) {
                btn.classList.toggle("active", preset.layers.includes(btn.dataset.layer));
              }
              persistCurrentPrefs();
            }
            runSearch();
          },
        })
      );
    }
  }

  // Layer pill multi-select
  if (layerPillsWrap) {
    for (const btn of layerPillsWrap.querySelectorAll(".pill-toggle")) {
      btn.addEventListener("click", () => {
        btn.classList.toggle("active");
        persistCurrentPrefs();
      });
    }
  }

  if (topkInput) {
    topkInput.addEventListener("input", () => {
      const parsed = Number.parseInt(topkInput.value, 10);
      if (Number.isFinite(parsed)) {
        persistCurrentPrefs();
      }
    });
    topkInput.addEventListener("change", () => {
      topkInput.value = String(clampTopK(topkInput.value, 10));
      persistCurrentPrefs();
    });
  }

  for (const cb of [ablateFts, ablateVec, ablateGraph, ablateRecency]) {
    if (cb) {
      cb.addEventListener("change", () => {
        persistCurrentPrefs();
      });
    }
  }

  if (expandHopsSelect) {
    expandHopsSelect.addEventListener("change", () => {
      expandHopsSelect.value = String(sanitizeExpandHops(expandHopsSelect.value, 1));
      updateAdvancedSummary();
      persistCurrentPrefs();
    });
  }

  for (const cb of [includeSupersededCb, includeRawEvidenceCb]) {
    if (cb) {
      cb.addEventListener("change", () => {
        updateAdvancedSummary();
        persistCurrentPrefs();
      });
    }
  }

  if (form) {
    form.addEventListener("submit", (ev) => {
      ev.preventDefault();
      runSearch();
    });
  }

  async function runSearch() {
    const query = (queryInput?.value || "").trim();
    if (!query) {
      showToast("请先输入检索查询词", "warn", 2600);
      queryInput?.focus();
      return;
    }

    const req = searchReq.begin();
    const layers = getSelectedLayers();
    const topK = clampTopK(topkInput?.value, 10);
    let asOfIso = null;
    if (asOfInput && asOfInput.value) {
      const parsed = new Date(asOfInput.value);
      if (!Number.isNaN(parsed.getTime())) {
        asOfIso = parsed.toISOString();
      }
    }

    const expandHops = sanitizeExpandHops(expandHopsSelect?.value, 1);
    const includeSuperseded = Boolean(includeSupersededCb?.checked);
    const includeRawEvidence = Boolean(includeRawEvidenceCb?.checked);

    const payload = {
      query,
      layers,
      top_k: topK,
      as_of: asOfIso,
      source_filter: (sourceInput?.value || "").trim() || null,
      tag_filter: (tagInput?.value || "").trim() || null,
      include_superseded: includeSuperseded,
      enable_fts: Boolean(ablateFts?.checked),
      enable_vector: Boolean(ablateVec?.checked),
      enable_graph: Boolean(ablateGraph?.checked),
      enable_recency: Boolean(ablateRecency?.checked),
      expand_hops: expandHops,
      include_raw_evidence: includeRawEvidence,
    };

    if (runBtn) runBtn.disabled = true;
    clear(resultsBox);
    resultsBox.appendChild(
      el("div", { className: "loading-box" }, el("span", { className: "spinner" }), "正在执行混合检索与打分拆解...")
    );

    try {
      const data = await api.post("/api/debug/search", payload, { signal: req.signal });
      if (req.isStale()) return;
      renderAnalysis(data.query_analysis, data.snapshot_stats);
      renderResults(data.results || []);
    } catch (err) {
      if (req.isStale() || isAbortError(err)) return;
      if (analysisBox) analysisBox.hidden = true;
      clear(resultsBox);
      resultsBox.appendChild(
        el(
          "div",
          { className: "alert alert-error items-center justify-between flex-wrap" },
          el("span", { text: `检索调试失败：${err.message}` }),
          el("button", {
            type: "button",
            className: "btn btn-sm",
            text: "重试",
            onClick: () => runSearch(),
          })
        )
      );
    } finally {
      if (!req.isStale() && runBtn) runBtn.disabled = false;
    }
  }

  function renderAnalysis(qa, snap) {
    if (!analysisBox) return;
    clear(analysisBox);
    if (!qa) {
      analysisBox.hidden = true;
      return;
    }
    analysisBox.hidden = false;

    const terms = Array.isArray(qa.cjk_terms) ? qa.cjk_terms : [];
    const cand = qa.candidate_counts || {};
    const vecMode = qa.vector_mode || "none";
    const vecModeClass =
      vecMode === "semantic" ? "badge-ok" : vecMode === "hash" ? "badge-warn" : "badge-error";

    const card = el(
      "div",
      { className: "card analysis-strip" },
      el(
        "div",
        { className: "flex items-center justify-between flex-wrap gap-2" },
        el(
          "div",
          { className: "flex items-center gap-2 flex-wrap" },
          el("strong", { text: "查询解析与阶段耗时" }),
          badge(`Vector Mode: ${vecMode}`, `${vecModeClass} badge-mono`),
          qa.as_of ? badge(`Time-Travel as_of: ${formatTimestamp(qa.as_of)}`, "badge-violet badge-mono") : null,
          snap ? badge(`Snapshot #${snap.cursor ?? 0} (${formatInt(snap.total_docs)} docs)`, "badge-mono") : null
        ),
        el(
          "div",
          { className: "flex items-center gap-2 flex-wrap" },
          badge(`Eligible ${formatInt(cand.eligible)}`, "badge-mono"),
          badge(`FTS Hits ${formatInt(cand.fts_hits)}`, "badge-mono"),
          badge(`Vec Hits ${formatInt(cand.vector_hits)}`, "badge-mono"),
          badge(`Graph Expanded ${formatInt(cand.graph_expanded)}`, "badge-accent badge-mono")
        )
      ),
      el(
        "div",
        { className: "analysis-row" },
        el("span", { className: "text-xs muted", text: "切分词项 (CJK/ASCII):" }),
        ...(terms.length
          ? terms.map((t) => el("span", { className: "term-chip", text: t }))
          : [el("span", { className: "text-xs muted", text: "(无词项)" })])
      ),
      el(
        "div",
        { className: "analysis-row" },
        el("span", { className: "text-xs muted", text: "FTS5 MATCH 表达式:" }),
        el("code", { className: "term-chip", text: qa.fts_query || "(disabled / empty)" })
      ),
      renderTimingBar(qa.timing_ms)
    );

    analysisBox.appendChild(card);
  }

  function renderResults(results) {
    clear(resultsBox);
    if (!results.length) {
      resultsBox.appendChild(
        el("div", { className: "empty-state", text: "本次检索无命中结果，可尝试放宽层级、来源、标签过滤或调整时间旅行点。" })
      );
      return;
    }

    const list = el("div", { className: "flex-col gap-3" });
    for (const r of results) {
      list.appendChild(renderResultCard(r));
    }
    resultsBox.appendChild(list);
  }

  function renderResultCard(r) {
    const b = r.score_breakdown || {};
    const temp = r.temporal || {};
    const isActiveAtAsOf = temp.is_active === true && Boolean(temp.superseded_by);
    const statusMeta = isActiveAtAsOf
      ? { label: "ACTIVE @ as_of", cls: "badge-ok", title: "" }
      : temporalBadgeMeta(factTemporalStatus(temp));
    const evIds = Array.isArray(r.evidence_event_ids) ? r.evidence_event_ids : [];
    const graphPaths = Array.isArray(b.graph_paths) ? b.graph_paths : [];
    const tags = Array.isArray(r.tags) ? r.tags : [];
    const entities = Array.isArray(r.entities) ? r.entities : [];

    const headerLeft = el(
      "div",
      { className: "flex items-center gap-2 flex-wrap" },
      el("span", { className: "rank-badge", text: `#${r.rank ?? "?"}` }),
      badge(layerLabel(r.layer), "badge-accent"),
      r.source_badge || r.source ? badge(r.source_badge || r.source, "badge-mono") : null,
      r.category ? badge(r.category, "badge-info") : null,
      badge(statusMeta.label, statusMeta.cls, statusMeta.title),
      Number(r.via_hop) > 0 ? badge(`+${r.via_hop}-Hop 图谱召回`, "badge-violet") : null
    );

    const headerRight = el(
      "div",
      { className: "flex items-center gap-2" },
      el("span", { className: "mono text-xs muted", text: r.id || "" }),
      r.layer === "facts" && typeof onJumpToFact === "function"
        ? el("button", {
            type: "button",
            className: "btn btn-sm btn-ghost",
            text: "查看图谱",
            onClick: () => onJumpToFact(r.id),
          })
        : null,
      el("span", { className: "score-pill", text: formatScore(r.score ?? b.final_score, 4) })
    );

    const contentBlock = el(
      "div",
      { className: "result-content" },
      r.topic
        ? el("div", { style: { fontWeight: "700", marginBottom: "4px" }, text: r.topic })
        : null,
      el("div", { text: r.text || "(空内容)" })
    );

    // Breakdown KV metrics
    const kvItems = [
      ["FTS5 Rank / RRF", `${b.fts_rank ?? "—"} / ${formatScore(b.fts_rrf, 4)}`],
      [
        "Vector Rank / Sim",
        `${b.vec_rank ?? "—"} / ${formatScore(b.vec_sim, 3)} (${b.used_semantic ? "sem" : "hash"})`,
      ],
      ["Vector RRF", formatScore(b.vec_rrf, 4)],
      ["Lexical Overlap", formatScore(b.lexical_score, 4)],
      ["1-Hop Graph Boost", `+${formatScore(b.graph_boost, 4)}`],
      [
        "Recency / Age",
        `${formatScore(b.recency_decay, 3)} (${b.age_days !== undefined && b.age_days !== null ? `${Number(b.age_days).toFixed(1)}d` : "--"})`,
      ],
      [
        "Heat / Bonus",
        `${b.heat ?? 1} / ${
          Number.isFinite(Number(b.heat_factor)) && Number(b.heat_factor) >= 1.0
            ? `×${formatScore(b.heat_factor, 3)}`
            : `+${formatScore(b.heat_factor, 3)}`
        }`,
      ],
      ["Layer Weight / Raw RRF", `×${formatScore(b.layer_weight, 2)} / ${formatScore(b.raw_rrf, 4)}`],
    ];

    const breakdownBox = el(
      "div",
      { className: "breakdown-box" },
      renderScoreBreakdownBar(b),
      el(
        "div",
        { className: "breakdown-grid" },
        ...kvItems.map(([k, v]) =>
          el("div", { className: "breakdown-kv" }, el("span", { className: "k", text: k }), el("span", { className: "v", text: v }))
        )
      )
    );

    // 1-Hop Graph Paths if present
    let graphPathsEl = null;
    if (graphPaths.length > 0) {
      graphPathsEl = el(
        "div",
        { className: "flex flex-wrap items-center gap-2 text-xs" },
        el("span", { className: "muted", text: "1-Hop 图谱路径:" }),
        ...graphPaths.map((gp) => {
          const via = gp.via_entity ? `@${gp.via_entity}` : gp.relation || "link";
          return badge(
            `${truncateText(gp.seed_fact_id, 14)} → ${via} (w=${formatScore(gp.weight, 2)}, +${formatScore(gp.hop_score, 3)})`,
            "badge-violet badge-mono"
          );
        })
      );
    }

    // Footer: tags, entities, evidence chips, temporal timestamps
    const footerMeta = el("div", { className: "flex flex-wrap items-center justify-between gap-2 text-xs" });
    const chipsLeft = el("div", { className: "flex flex-wrap items-center gap-1" });
    tags.forEach((t) => chipsLeft.appendChild(badge(`#${t}`, "")));
    entities.forEach((ent) => chipsLeft.appendChild(badge(`@${ent}`, "badge-warn")));

    const evRight = el("div", { className: "flex flex-wrap items-center gap-1" });
    if (r.layer === "events" && r.id) {
      evRight.appendChild(el("span", { className: "muted", text: "原话:" }));
      evRight.appendChild(evidenceChip(r.id, onOpenEvidence));
    } else if (evIds.length > 0) {
      evRight.appendChild(el("span", { className: "muted", text: "证据链:" }));
      evIds.forEach((eid) => evRight.appendChild(evidenceChip(eid, onOpenEvidence)));
    } else {
      evRight.appendChild(el("span", { className: "muted", text: "无关联 Layer 0 证据 ID" }));
    }
    footerMeta.appendChild(chipsLeft);
    footerMeta.appendChild(evRight);

    const rawEvents = Array.isArray(r.evidence_events) ? r.evidence_events : [];
    const rawEvidenceEl =
      rawEvents.length > 0 ? renderRawEvidenceSection(r, rawEvents, onOpenEvidence) : null;

    const temporalLine = el(
      "div",
      { className: "text-xs muted mono flex flex-wrap gap-3" },
      temp.valid_from ? el("span", { text: `valid_from: ${formatTimestamp(temp.valid_from)}` }) : null,
      temp.valid_until ? el("span", { text: `valid_until: ${formatTimestamp(temp.valid_until)}` }) : null,
      temp.superseded_by ? el("span", { text: `superseded_by: ${temp.superseded_by}` }) : null,
      temp.updated_at ? el("span", { text: `updated: ${formatTimestamp(temp.updated_at)}` }) : null
    );

    return el(
      "article",
      { className: "result-card" },
      el("div", { className: "result-header" }, headerLeft, headerRight),
      contentBlock,
      breakdownBox,
      graphPathsEl,
      footerMeta,
      rawEvidenceEl,
      temporalLine
    );
  }

  function reset() {
    searchReq.cancel();
    if (queryInput) queryInput.value = "";
    if (asOfInput) asOfInput.value = "";
    if (sourceInput) sourceInput.value = "";
    if (tagInput) tagInput.value = "";
    if (runBtn) runBtn.disabled = false;
    if (analysisBox) {
      clear(analysisBox);
      analysisBox.hidden = true;
    }
    if (resultsBox) {
      clear(resultsBox);
    }
  }

  return { runSearch, reset };
}

function renderRawEvidenceSection(result, rawEvents, onOpenEvidence) {
  const safeKey = `${String(result.rank ?? "x")}_${String(result.id || "item")}`.replace(
    /[^a-zA-Z0-9_-]/g,
    "_"
  );
  const bodyId = `raw-evidence-body-${safeKey}`;
  const listWrap = el("div", { id: bodyId, className: "raw-evidence-list" });
  const caret = el("span", { className: "mono text-xs muted", text: "收起 ▲" });

  for (const ev of rawEvents) {
    if (!ev || typeof ev !== "object") continue;
    const dlg = ev.dialogue && typeof ev.dialogue === "object" ? ev.dialogue : {};
    const userText = typeof dlg.user === "string" ? dlg.user : "";
    const asstText = typeof dlg.assistant === "string" ? dlg.assistant : "";
    const verbatim = typeof ev.verbatim === "string" ? ev.verbatim : "";
    const amendments = Array.isArray(ev.amendments) ? ev.amendments : [];
    const tsLabel = formatTimestamp(ev.timestamp || ev.timestamp_utc || ev.timestamp_epoch);

    const itemHeader = el(
      "div",
      { className: "raw-evidence-item-head" },
      el(
        "div",
        { className: "flex items-center gap-1 flex-wrap" },
        ev.id ? evidenceChip(ev.id, onOpenEvidence) : null,
        ev.source_badge || ev.source_client
          ? badge(ev.source_badge || ev.source_client, "badge-mono")
          : null,
        ev.seq !== undefined && ev.seq !== null ? badge(`#${ev.seq}`, "badge-mono") : null,
        ev.tag ? badge(`#${ev.tag}`, "") : null,
        ev.archive_state ? badge(ev.archive_state, statusToBadgeClass(ev.archive_state)) : null
      ),
      el("span", { className: "text-xs muted mono", text: tsLabel })
    );

    const turns = [];
    if (userText) {
      turns.push(
        el(
          "div",
          { className: "dialogue-turn user" },
          el("div", { className: "dialogue-speaker" }, el("span", { text: "BOISER" })),
          el("div", { className: "dialogue-text", text: userText })
        )
      );
    }
    if (asstText) {
      turns.push(
        el(
          "div",
          { className: "dialogue-turn assistant" },
          el("div", { className: "dialogue-speaker" }, el("span", { text: "哈基米" })),
          el("div", { className: "dialogue-text", text: asstText })
        )
      );
    }
    if (!turns.length && verbatim) {
      turns.push(el("pre", { className: "raw-evidence-verbatim", text: verbatim }));
    }

    listWrap.appendChild(
      el(
        "div",
        { className: "raw-evidence-item" },
        itemHeader,
        ...turns,
        amendments.length > 0
          ? el("div", {
              className: "text-xs muted",
              text: `含 ${amendments.length} 条 append-only 修订记录（点击上方证据 ID 查看完整时间线）`,
            })
          : null
      )
    );
  }

  let toggleBtn;
  const toggle = () => {
    const opening = listWrap.hidden;
    listWrap.hidden = !opening;
    toggleBtn.setAttribute("aria-expanded", opening ? "true" : "false");
    caret.textContent = opening ? "收起 ▲" : "展开 ▼";
  };

  toggleBtn = el(
    "button",
    {
      type: "button",
      className: "raw-evidence-toggle",
      "aria-expanded": "true",
      "aria-controls": bodyId,
      onClick: toggle,
    },
    el(
      "span",
      { className: "flex items-center gap-2" },
      el("strong", { className: "text-xs", text: "Layer 0 原话证据详情" }),
      badge(`${rawEvents.length} 条`, "badge-accent badge-mono")
    ),
    caret
  );

  return el("div", { className: "raw-evidence-box" }, toggleBtn, listWrap);
}

/* ==========================================================================
   Recall Benchmark Tab
   ========================================================================== */

export function createBenchmarkController({ api }) {
  const container = document.getElementById("benchmark-content");
  const runBtn = document.getElementById("benchmark-run-btn");
  const topkSelect = document.getElementById("benchmark-topk");
  const benchReq = createLatestRequest();
  let lastResult = null;
  let activeCategory = "all";
  let lastRequestedTopK = loadDebuggerPrefs().benchTopK;

  if (topkSelect) {
    topkSelect.value = String(lastRequestedTopK);
    topkSelect.addEventListener("change", () => {
      const nextTopK = sanitizeBenchTopK(topkSelect.value, 5);
      topkSelect.value = String(nextTopK);
      lastRequestedTopK = nextTopK;
      updateDebuggerPrefs({ benchTopK: nextTopK });
    });
  }

  if (runBtn) {
    runBtn.addEventListener("click", () => runBenchmark());
  }

  async function runBenchmark() {
    if (!container) return;
    const req = benchReq.begin();
    const topK = sanitizeBenchTopK(topkSelect?.value, loadDebuggerPrefs().benchTopK);
    lastRequestedTopK = topK;
    if (topkSelect) topkSelect.value = String(topK);
    updateDebuggerPrefs({ benchTopK: topK });

    if (runBtn) runBtn.disabled = true;
    clear(container);
    container.appendChild(
      el(
        "div",
        { className: "loading-box" },
        el("span", { className: "spinner" }),
        `正在隔离语料库上运行 4 模式消融召回基准测试（Top-K=${topK}，约 1-2 秒）...`
      )
    );

    try {
      const data = await api.post("/api/benchmark/run", { top_k: topK }, { signal: req.signal });
      if (req.isStale()) return;
      lastResult = data;
      activeCategory = "all";
      render(data);
      const sm = data.summary_metrics || {};
      showToast(
        `基准评测完成 (Top-K=${topK})：Pass ${sm.passed_cases ?? 0}/${sm.total_cases ?? 0} · MRR ${formatPct(sm.mrr)}`,
        "ok",
        3600
      );
    } catch (err) {
      if (req.isStale() || isAbortError(err)) return;
      clear(container);
      const hint =
        err.status === 503
          ? "评测引擎模块暂不可用 (503 benchmark_unavailable)，请确认 eval_benchmark.py 已安装。"
          : `运行召回基准测试失败：${err.message}`;
      container.appendChild(
        el(
          "div",
          { className: "alert alert-error items-center justify-between flex-wrap" },
          el("span", { text: hint }),
          el("button", {
            type: "button",
            className: "btn btn-sm",
            text: "重试",
            onClick: () => runBenchmark(),
          })
        )
      );
    } finally {
      if (!req.isStale() && runBtn) runBtn.disabled = false;
    }
  }

  function render(data) {
    clear(container);
    const sm = data.summary_metrics || {};
    const corpus = data.corpus_stats || {};
    const ablations = Array.isArray(data.ablations) ? data.ablations : [];
    const byCat = data.by_category || {};
    const cases = Array.isArray(data.cases) ? data.cases : [];

    // Corpus stats strip
    const effectiveTopK = Number.isFinite(Number(data.top_k)) ? Number(data.top_k) : lastRequestedTopK;
    const topKLabel =
      lastRequestedTopK && effectiveTopK !== lastRequestedTopK
        ? `Top-K: ${lastRequestedTopK} (实际 ${effectiveTopK})`
        : `Top-K: ${effectiveTopK}`;

    const corpusBar = el(
      "div",
      { className: "card card-compact mb-4 flex items-center justify-between flex-wrap gap-2 text-xs" },
      el(
        "div",
        { className: "flex items-center gap-2 flex-wrap" },
        badge(`Benchmark v${data.benchmark_version || "1.0"}`, "badge-accent badge-mono"),
        badge(topKLabel, "badge-info badge-mono"),
        badge(`语料总文档 ${formatInt(corpus.total_docs)}`, "badge-mono"),
        badge(`Facts ${formatInt(corpus.facts_active)} active / ${formatInt(corpus.facts_superseded)} superseded`, "badge-mono"),
        badge(`Episodes ${formatInt(corpus.episodes)} · Events ${formatInt(corpus.events)} · NB ${formatInt(corpus.notebook)} · Notes ${formatInt(corpus.notes)}`, "badge-mono"),
        badge(`Graph ${formatInt(corpus.graph_entities)} entities / ${formatInt(corpus.graph_links)} links`, "badge-mono")
      ),
      el(
        "div",
        { className: "flex items-center gap-2 muted mono" },
        el("span", { text: `总耗时 ${formatMs(data.duration_ms)}` }),
        el("span", { text: `· ${formatTimestamp(data.generated_at)}` })
      )
    );

    // 6 Headline Metric Cards
    const metricsGrid = el(
      "div",
      { className: "grid-6 mb-4" },
      benchMetricCard("Recall@1", formatPct(sm.recall_at_1), "首条精准命中", sm.recall_at_1),
      benchMetricCard("Recall@3", formatPct(sm.recall_at_3), "Top-3 召回率", sm.recall_at_3),
      benchMetricCard("Recall@5", formatPct(sm.recall_at_5), "Top-5 召回率", sm.recall_at_5),
      benchMetricCard("MRR", formatPct(sm.mrr), "平均倒数排名", sm.mrr),
      benchMetricCard("NDCG@5", formatPct(sm.ndcg_at_5), "排序质量指标", sm.ndcg_at_5),
      el(
        "div",
        { className: "kpi-card zone-2" },
        el("div", { className: "kpi-label" }, el("span", { text: "平均耗时" }), badge(`${sm.passed_cases ?? 0}/${sm.total_cases ?? 0} PASS`, "badge-ok")),
        el("div", { className: "kpi-value", text: formatMs(sm.avg_latency_ms) }),
        el("div", { className: "kpi-meta", text: `Pass Rate ${formatPct(sm.pass_rate)}` })
      )
    );

    // Ablation Chart + Summary Table
    const ablationCard = el(
      "div",
      { className: "card mb-4" },
      el(
        "div",
        { className: "section-header" },
        el("h4", { className: "section-title" }, "4 模式消融对比图", el("span", { className: "section-subtitle", text: "FTS Only vs Vector Only vs No Graph vs Full Hybrid RRF" }))
      ),
      renderAblationChart(ablations),
      el(
        "div",
        { className: "table-wrap mt-4" },
        el(
          "table",
          { className: "data-table" },
          el(
            "thead",
            null,
            el(
              "tr",
              null,
              el("th", { text: "消融模式" }),
              el("th", { text: "Recall@1" }),
              el("th", { text: "Recall@3" }),
              el("th", { text: "Recall@5" }),
              el("th", { text: "MRR" }),
              el("th", { text: "NDCG@5" }),
              el("th", { text: "通过用例" }),
              el("th", { text: "平均延迟" })
            )
          ),
          el(
            "tbody",
            null,
            ...ablations.map((ab) =>
              el(
                "tr",
                { className: ab.mode === "full_hybrid" ? "selected" : "" },
                el(
                  "td",
                  null,
                  el("div", { style: { fontWeight: "600" }, text: ab.label || ab.mode }),
                  ab.description ? el("div", { className: "text-xs muted", text: ab.description }) : null
                ),
                el("td", { className: "mono", text: formatPct(ab.recall_at_1) }),
                el("td", { className: "mono", text: formatPct(ab.recall_at_3) }),
                el("td", { className: "mono", text: formatPct(ab.recall_at_5) }),
                el("td", { className: "mono", text: formatPct(ab.mrr) }),
                el("td", { className: "mono", text: formatPct(ab.ndcg_at_5) }),
                el("td", { className: "mono", text: `${ab.passed_cases ?? 0}/${ab.total_cases ?? 0}` }),
                el("td", { className: "mono", text: formatMs(ab.avg_latency_ms) })
              )
            )
          )
        )
      )
    );

    // Per-Case Diagnostic Table with Category Filter
    const catPills = el("div", { className: "pill-group" });
    const allPill = el("button", {
      type: "button",
      className: `pill-toggle ${activeCategory === "all" ? "active" : ""}`,
      text: `全部 (${cases.length})`,
      onClick: () => {
        activeCategory = "all";
        render(lastResult);
      },
    });
    catPills.appendChild(allPill);

    for (const [catKey, catStat] of Object.entries(byCat)) {
      catPills.appendChild(
        el("button", {
          type: "button",
          className: `pill-toggle ${activeCategory === catKey ? "active" : ""}`,
          text: `${catStat.label || catKey} (${catStat.passed}/${catStat.total})`,
          onClick: () => {
            activeCategory = catKey;
            render(lastResult);
          },
        })
      );
    }

    const filteredCases =
      activeCategory === "all" ? cases : cases.filter((c) => c.category === activeCategory);

    const caseTbody = el("tbody");
    for (const c of filteredCases) {
      const topHits = Array.isArray(c.top_hits) ? c.top_hits : [];
      const abRanks = c.ablation_ranks || {};
      const detailRow = el("tr", { hidden: true });
      const detailTd = el("td", { colspan: "6", style: { background: "var(--bg-input)" } });
      detailRow.appendChild(detailTd);

      const populateDetail = () => {
        clear(detailTd);
        const hitsGrid = el("div", { className: "flex-col gap-2" });
        hitsGrid.appendChild(
          el(
            "div",
            { className: "flex flex-wrap gap-2 text-xs muted mono" },
            el("span", { text: `Expected IDs: ${(c.expected_ids || []).join(", ") || "—"}` }),
            c.forbidden_ids?.length
              ? el("span", { text: `Forbidden IDs: ${c.forbidden_ids.join(", ")}` })
              : null,
            c.as_of ? el("span", { text: `as_of: ${formatTimestamp(c.as_of)}` }) : null
          )
        );
        for (const h of topHits) {
          const sb = h.score_breakdown || {};
          hitsGrid.appendChild(
            el(
              "div",
              { className: "card card-compact" },
              el(
                "div",
                { className: "flex items-center justify-between flex-wrap gap-2 mb-1" },
                el(
                  "div",
                  { className: "flex items-center gap-2 flex-wrap" },
                  badge(`#${h.rank}`, "badge-accent badge-mono"),
                  badge(h.layer || "--", ""),
                  el("strong", { className: "text-sm", text: h.topic || h.id }),
                  h.expected ? badge("EXPECTED HIT", "badge-ok") : null,
                  h.forbidden ? badge("FORBIDDEN!", "badge-error") : null,
                  Number(h.via_hop) > 0 ? badge(`+${h.via_hop}-Hop`, "badge-violet") : null
                ),
                badge(`score ${formatScore(h.score, 4)}`, "badge-mono")
              ),
              el(
                "div",
                { className: "flex flex-wrap gap-2 text-xs muted mono" },
                el("span", { text: `fts=${sb.fts_rank != null ? `#${sb.fts_rank}` : "—"} (${formatScore(sb.fts_rrf, 4)})` }),
                el("span", { text: `vec=${sb.vec_rank != null ? `#${sb.vec_rank}` : "—"} sim=${formatScore(sb.vec_sim, 3)}` }),
                el("span", { text: `lex=${formatScore(sb.lexical_score, 3)}` }),
                el("span", { text: `graph=+${formatScore(sb.graph_boost, 3)}` }),
                el("span", { text: `rec=${formatScore(sb.recency_bonus ?? sb.recency_decay, 3)}` }),
                el("span", { text: `heat=+${formatScore(sb.heat_bonus ?? sb.heat_factor, 3)}` })
              )
            )
          );
        }
        detailTd.appendChild(hitsGrid);
      };

      const toggleBtn = el("button", {
        type: "button",
        className: "btn btn-xs btn-ghost",
        text: "拆解 ▼",
        onClick: () => {
          const opening = detailRow.hidden;
          if (opening && !detailTd.childNodes.length) populateDetail();
          detailRow.hidden = !opening;
          toggleBtn.textContent = opening ? "收起 ▲" : "拆解 ▼";
        },
      });

      const topHitPreview = topHits.slice(0, 2).map((h) =>
        el(
          "div",
          { className: "text-xs hit-preview-row" },
          badge(`#${h.rank}`, h.expected ? "badge-ok badge-mono" : h.forbidden ? "badge-error badge-mono" : "badge-mono"),
          el("span", { className: "hit-preview-text", title: h.topic || h.id, text: h.topic || h.id })
        )
      );

      const mainRow = el(
        "tr",
        null,
        el(
          "td",
          { className: "cell-wrap" },
          el("div", { className: "mono text-xs muted truncate", title: c.case_id, text: c.case_id }),
          badge(c.category_label || c.category, "badge-info")
        ),
        el(
          "td",
          { className: "cell-wrap" },
          el("div", { style: { fontWeight: "600" }, text: c.query }),
          el("div", { className: "text-xs muted mono mt-1 truncate", title: (c.layers || []).join(", "), text: (c.layers || []).join(", ") })
        ),
        el(
          "td",
          null,
          el(
            "div",
            { className: "ablation-rank-grid mono text-xs" },
            badge(`FTS:${abRanks.fts_only ?? "—"}`, abRanks.fts_only === 1 ? "badge-ok" : ""),
            badge(`Vec:${abRanks.vector_only ?? "—"}`, abRanks.vector_only === 1 ? "badge-ok" : ""),
            badge(`NoG:${abRanks.no_graph ?? "—"}`, abRanks.no_graph === 1 ? "badge-ok" : ""),
            badge(`Full:${abRanks.full_hybrid ?? "—"}`, abRanks.full_hybrid === 1 ? "badge-ok" : "badge-warn")
          )
        ),
        el("td", null, el("div", { className: "flex-col gap-1" }, ...topHitPreview)),
        el(
          "td",
          null,
          badge(c.passed ? "PASS" : "FAIL", c.passed ? "badge-ok" : "badge-error"),
          el("div", { className: "text-xs muted mono mt-1", text: `MRR ${formatScore(c.mrr, 2)}` })
        ),
        el("td", { className: "text-right" }, toggleBtn)
      );

      caseTbody.appendChild(mainRow);
      caseTbody.appendChild(detailRow);
    }

    const casesCard = el(
      "div",
      { className: "card" },
      el(
        "div",
        { className: "section-header" },
        el("h4", { className: "section-title" }, "逐用例诊断明细", el("span", { className: "section-subtitle", text: `${filteredCases.length} Cases` })),
        catPills
      ),
      el(
        "div",
        { className: "table-wrap" },
        el(
          "table",
          { className: "data-table table-compact benchmark-cases-table" },
          el(
            "thead",
            null,
            el(
              "tr",
              null,
              el("th", { className: "col-case", text: "用例 / 类别" }),
              el("th", { className: "col-query", text: "查询词" }),
              el("th", { className: "col-ablation", text: "消融排名" }),
              el("th", { className: "col-hits", text: "Top 命中预览" }),
              el("th", { className: "col-status", text: "状态" }),
              el("th", { className: "col-action text-right", text: "详情" })
            )
          ),
          caseTbody
        )
      )
    );

    container.appendChild(corpusBar);
    container.appendChild(metricsGrid);
    container.appendChild(ablationCard);
    container.appendChild(casesCard);
  }

  function reset() {
    benchReq.cancel();
    lastResult = null;
    activeCategory = "all";
    if (runBtn) runBtn.disabled = false;
    clear(container);
  }

  return { runBenchmark, reset };
}

function benchMetricCard(label, valueText, sub, rawRatio) {
  const ratio = Number(rawRatio) || 0;
  const cls = ratio >= 0.85 ? "metric-good" : "metric-warn";
  return el(
    "div",
    { className: `kpi-card ${cls}` },
    el("div", { className: "kpi-label" }, el("span", { text: label })),
    el("div", { className: "kpi-value", text: valueText }),
    el("div", { className: "kpi-meta", text: sub })
  );
}
