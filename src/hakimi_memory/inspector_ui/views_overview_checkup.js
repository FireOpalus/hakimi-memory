/**
 * Hakimi Memory Inspector — Overview & Checkup Views + Safe Supersede Modal
 */

import {
  EPISODES,
  el,
  clear,
  badge,
  createFocusTrap,
  createLatestRequest,
  evidenceChip,
  formatBytes,
  formatInt,
  formatPct,
  formatRelativeTime,
  formatScore,
  formatTimestamp,
  formatUptime,
  isAbortError,
  showToast,
  statusToBadgeClass,
  truncateText,
} from "./utils.js";
import { renderActivity } from "./activity_window.js";
import { renderCoverageBar, renderHealthGauge } from "./charts.js";

const CANONICAL_CLIENTS = [
  { key: "antigravity_mac", badge: "[AGY]" },
  { key: "surf_tg", badge: "[TG]" },
  { key: "surf_qq", badge: "[QQ]" },
  { key: "surf_voice", badge: "[Voice]" },
  { key: "hermes", badge: "[Hermes]" },
  { key: "antigravity_cloud", badge: "[AGY-Cloud]" },
];

const OVERVIEW_PREFS_KEY = "hakimi.inspector.overview.v1";
const ALLOWED_BACKFILL_LIMITS = [32, 64, 128, 200];

function sanitizeBackfillLimit(val, fallback = 32) {
  const n = Number.parseInt(val, 10);
  return ALLOWED_BACKFILL_LIMITS.includes(n) ? n : fallback;
}

function loadOverviewPrefs() {
  const defaults = { backfillLimit: 32 };
  try {
    const rawText = window.localStorage.getItem(OVERVIEW_PREFS_KEY);
    if (!rawText) return defaults;
    const raw = JSON.parse(rawText);
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) return defaults;
    return {
      backfillLimit: sanitizeBackfillLimit(raw.backfillLimit, defaults.backfillLimit),
    };
  } catch {
    return defaults;
  }
}

function updateOverviewPrefs(patch) {
  const prev = loadOverviewPrefs();
  const merged = {
    ...prev,
    ...(patch && typeof patch === "object" ? patch : {}),
  };
  const payload = {
    backfillLimit: sanitizeBackfillLimit(merged.backfillLimit, 32),
  };
  try {
    window.localStorage.setItem(OVERVIEW_PREFS_KEY, JSON.stringify(payload));
  } catch {
    // Ignore storage quota / privacy mode errors
  }
  return payload;
}

let latestEncryptionAudit = null;
const encryptionAuditListeners = new Set();

function extractEncryptionAudit(report) {
  if (!report || typeof report !== "object") return null;
  const checks = Array.isArray(report.checks) ? report.checks : [];
  const sec = checks.find((c) => c && c.id === "storage_security");
  if (!sec || !sec.metrics || typeof sec.metrics !== "object") return null;
  const m = sec.metrics;
  const verified = Number(m.fernet_blobs_verified);
  const nonFernet = Number(m.non_fernet_blobs);
  if (!Number.isFinite(verified) && !Number.isFinite(nonFernet)) return null;
  const sessChecked = Number(m.session_dbs_checked);
  const sessFailed = Number(m.session_dbs_failed);
  const wsChecked = Number(m.workspace_dbs_checked);
  const wsFailed = Number(m.workspace_dbs_failed);
  return {
    generated_at: report.generated_at || null,
    status: sec.status || null,
    fernet_blobs_verified: Number.isFinite(verified) ? verified : null,
    non_fernet_blobs: Number.isFinite(nonFernet) ? nonFernet : null,
    session_dbs_checked: Number.isFinite(sessChecked) ? sessChecked : null,
    session_dbs_failed: Number.isFinite(sessFailed) ? sessFailed : null,
    workspace_dbs_checked: Number.isFinite(wsChecked) ? wsChecked : null,
    workspace_dbs_failed: Number.isFinite(wsFailed) ? wsFailed : null,
  };
}

function publishEncryptionAudit(report) {
  const next = extractEncryptionAudit(report);
  if (!next) return;
  latestEncryptionAudit = next;
  for (const fn of encryptionAuditListeners) {
    try {
      fn(next);
    } catch {
      // Ignore listener errors
    }
  }
}

/* ==========================================================================
   Overview Tab
   ========================================================================== */

export function createOverviewController({ api, graph, onJumpToFact, onMetadataUpdate, onDataMutated = null }) {
  const container = document.getElementById("overview-content");
  const refreshBtn = document.getElementById("overview-refresh-btn");
  const loadReq = createLatestRequest();
  let pendingConfirmAction = null;
  let lastData = null;
  let backfillLimit = loadOverviewPrefs().backfillLimit;
  let auditSummarySlot = null;

  encryptionAuditListeners.add(() => {
    if (auditSummarySlot && auditSummarySlot.isConnected) {
      renderEncryptionAuditStrip(auditSummarySlot, latestEncryptionAudit);
    }
  });

  if (refreshBtn) {
    refreshBtn.addEventListener("click", () => load(true));
  }

  async function load(manual = false) {
    if (!container) return;
    const req = loadReq.begin();
    if (refreshBtn) refreshBtn.disabled = true;
    if (!lastData) {
      clear(container);
      container.appendChild(
        el("div", { className: "loading-box" }, el("span", { className: "spinner" }), "加载总览指标...")
      );
    }
    try {
      const data = await api.get("/api/overview", null, { signal: req.signal });
      if (req.isStale()) return;
      lastData = data;
      if (typeof onMetadataUpdate === "function") onMetadataUpdate(data);
      render(data);
      if (manual) showToast("总览数据已刷新", "ok", 2200);
    } catch (err) {
      if (req.isStale() || isAbortError(err)) return;
      lastData = null;
      clear(container);
      container.appendChild(
        el(
          "div",
          { className: "alert alert-error items-center justify-between flex-wrap" },
          el("span", { text: `加载总览失败：${err.message}` }),
          el("button", {
            type: "button",
            className: "btn btn-sm",
            text: "重试",
            onClick: () => load(manual),
          })
        )
      );
    } finally {
      if (!req.isStale() && refreshBtn) refreshBtn.disabled = false;
    }
  }

  function updateActivity() {
    const slot = container?.querySelector(".activity-slot");
    if (!slot || !container.closest(".view-panel.active")) return;
    if (!graph?.nodes.length || graph.dataTier === "core") {
      slot.replaceChildren();
      slot.hidden = true;
      return;
    }
    const end = graph.asOfTs === null ? "当前星图可见范围" : "回溯至 " + formatTimestamp(graph.asOfTs);
    slot.hidden = false;
    slot.replaceChildren(
      el("div", { className: "activity-caption" },
        el("h3", { text: "最近 14 天" }),
        el("span", { text: end + " · 私人记忆" })),
      renderActivity(graph, onJumpToFact));
  }

  function render(data) {
    clear(container);
    const owner = data.owner || {};
    const selfStats = data.self || {};
    const sessions = data.sessions || {};
    const world = data.world || {};
    const snapshot = data.snapshot || {};
    const storage = data.storage || {};
    const pipeline = data.pipeline || {};
    const router = pipeline.llm_router || {};

    // 1. KPI Summary Grid (Zone 2 / Self / Zone 1 / Zone 0)
    const kpiGrid = el(
      "div",
      { className: "grid-5 mb-4" },
      kpiCard({
        zoneClass: "zone-2",
        label: "对话原文",
        tag: "不可变",
        value: formatInt(owner.events_total),
        meta: [
          `活跃 ${formatInt(owner.events_active)}`,
          `摘要 ${formatInt(owner.events_summarized)}`,
          `归档 ${formatInt(owner.events_archived)}`,
        ],
      }),
      kpiCard({
        zoneClass: "zone-2",
        label: "语义事实",
        tag: "双时态",
        value: formatInt(owner.total_entries),
        meta: [
          `有效 ${formatInt(owner.active_entries)}`,
          `已替代 ${formatInt(owner.superseded_entries)}`,
          `实体 ${formatInt(owner.entities_count)} · 关系 ${formatInt(owner.links_count)}`,
        ],
      }),
      kpiCard({
        zoneClass: "zone-2",
        label: EPISODES ? "归档与笔记" : "小本本与笔记",
        tag: "私人",
        value: formatInt(
          (EPISODES ? Number(owner.episodes_count) || 0 : 0) +
            (Number(owner.notebook_entries) || 0) +
            (Number(owner.notes_docs) || 0)
        ),
        meta: [
          ...(EPISODES ? [`归档 ${formatInt(owner.episodes_count)}`] : []),
          `条目 ${formatInt(owner.notebook_entries)}`,
          `文档 ${formatInt(owner.notes_docs)}`,
        ],
      }),
      kpiCard({
        zoneClass: "zone-self",
        label: "自身记忆",
        tag: "Self",
        value: formatInt(selfStats.self_facts_count),
        meta: [
          `自身记忆 ${formatInt(selfStats.self_facts_count)} 条 · 其中 ${formatInt(
            selfStats.self_with_public_lens ??
              Math.min(Number(selfStats.self_facts_count) || 0, Number(world.public_experiences_count) || 0)
          )} 条具备公开切面`,
          `个人经历 ${formatInt(selfStats.self_personal_count)} · 场域社交 ${formatInt(selfStats.self_social_count)}`,
          `原事件 ${formatInt(selfStats.self_events_count)}`,
        ],
      }),
      kpiCard({
        zoneClass: "zone-1",
        label: "会话记忆",
        tag: `${formatInt(sessions.count)} 库`,
        value: formatInt(sessions.total_dual_entries),
        meta: [
          `${formatInt(sessions.total_dual_chars)} 字`,
          `失败 ${formatInt(sessions.total_failed_slices)}`,
          `待确认 ${formatInt(sessions.total_unconfirmed_slices)}`,
        ],
        warnMeta:
          (Number(sessions.total_failed_slices) || 0) > 0 ||
          (Number(sessions.total_unconfirmed_slices) || 0) > 0,
      })
    );

    // Zone 0 compact strip
    const worldStrip = el(
      "div",
      { className: "card card-compact mb-4 flex items-center justify-between flex-wrap gap-3" },
      el(
        "div",
        { className: "flex items-center gap-2 flex-wrap" },
        badge("公共世界", "badge-ok"),
        el("span", { className: "text-sm secondary", text: "与私人区及 Self 区物理隔离存储" })
      ),
      el(
        "div",
        { className: "flex items-center gap-2 flex-wrap" },
        badge(`公开经历 ${formatInt(world.public_experiences_count)}`, "badge-ok badge-mono"),
        badge(`待处理 ${formatInt(world.public_ledger_pending)}`, "badge-mono"),
        badge(`公共交互 ${formatInt(world.public_interactions_count)}`, "badge-mono"),
        badge(`群组待分享 ${formatInt(world.group_pending_shares)}`, "badge-mono"),
        badge(`世界事件 ${formatInt(world.world_events_count)}`, "badge-mono")
      )
    );

    // 2. Client Activity Pill Grid
    const activityMap = data.client_activity || {};
    const mergedClients = [];
    const seenKeys = new Set();

    for (const c of CANONICAL_CLIENTS) {
      let matchedKey = null;
      let matchedVal = null;
      for (const [k, v] of Object.entries(activityMap)) {
        if (k === c.key || (v && v.badge === c.badge)) {
          matchedKey = k;
          matchedVal = v;
          break;
        }
      }
      if (matchedKey) seenKeys.add(matchedKey);
      mergedClients.push({
        badge: matchedVal?.badge || c.badge,
        key: matchedKey || c.key,
        count: matchedVal?.count ?? 0,
        active_count: matchedVal?.active_count ?? 0,
        latest_iso: matchedVal?.latest_iso || matchedVal?.latest_timestamp || null,
        latest_tag: matchedVal?.latest_tag || "",
      });
    }
    for (const [k, v] of Object.entries(activityMap)) {
      if (seenKeys.has(k)) continue;
      mergedClients.push({
        badge: v?.badge || `[${k}]`,
        key: k,
        count: v?.count ?? 0,
        active_count: v?.active_count ?? 0,
        latest_iso: v?.latest_iso || v?.latest_timestamp || null,
        latest_tag: v?.latest_tag || "",
      });
    }

    const clientCard = el(
      "div",
      { className: "card mb-4" },
      el(
        "div",
        { className: "section-header" },
        el("h4", { className: "section-title" }, "终端写入量"),
        el("span", { className: "text-xs muted mono", text: `Cursor #${owner.cursor ?? 0}` })
      ),
      el(
        "div",
        { className: "client-pill-grid" },
        ...mergedClients.map((item) =>
          el(
            "div",
            { className: "client-pill" },
            el(
              "div",
              { className: "client-pill-top" },
              el("span", { className: "client-pill-name", text: item.badge }),
              el("span", { className: "client-pill-count", text: formatInt(item.count) })
            ),
            el(
              "div",
              { className: "client-pill-seen", title: formatTimestamp(item.latest_iso) },
              item.latest_iso
                ? `最近写入 ${formatRelativeTime(item.latest_iso)}`
                : "暂无写入记录"
            ),
            el(
              "div",
              { className: "text-xs muted flex items-center justify-between" },
              el("span", { text: `活跃 ${formatInt(item.active_count)}` }),
              item.latest_tag ? el("span", { className: "mono", text: `#${item.latest_tag}` }) : null
            )
          )
        )
      )
    );

    // 3. Retrieval Snapshot + Storage Encryption (2 columns)
    const totalDocs = Number(snapshot.total_docs) || 0;
    const semVec = Number(snapshot.semantic_vectors) || 0;
    const legVec = Number(snapshot.legacy_vectors) || 0;
    const missVec = Math.max(0, totalDocs - semVec - legVec);
    const vecCov = owner.vector_coverage || {};

    const snapshotCard = el(
      "div",
      { className: "card" },
      el(
        "div",
        { className: "section-header" },
        el("h4", { className: "section-title" }, "检索与向量覆盖率"),
        badge(`Cursor #${snapshot.cursor ?? 0}`, "badge-accent badge-mono")
      ),
      renderCoverageBar(semVec, legVec, missVec),
      el(
        "div",
        { className: "flex flex-wrap gap-2 mt-3" },
        badge(`索引总文档: ${formatInt(totalDocs)}`, "badge-mono"),
        badge(`实体: ${formatInt(snapshot.graph_entities)}`, "badge-mono"),
        badge(`图谱边: ${formatInt(snapshot.graph_links)}`, "badge-mono"),
        badge(`向量维度: ${snapshot.vector_dim ?? pipeline.embedding_dim ?? 768}d`, "badge-mono")
      ),
      el(
        "div",
        { className: "flex flex-wrap gap-2 mt-3 text-xs" },
        el("span", { className: "muted", text: "分表 Semantic 覆盖率:" }),
        badge(`Facts ${formatPct(vecCov.facts)}`, (vecCov.facts ?? 1) >= 0.9 ? "badge-ok" : "badge-warn"),
        EPISODES && badge(`Episodes ${formatPct(vecCov.episodes)}`, (vecCov.episodes ?? 1) >= 0.9 ? "badge-ok" : "badge-warn"),
        badge(`Events ${formatPct(vecCov.events)}`, (vecCov.events ?? 1) >= 0.9 ? "badge-ok" : "badge-warn")
      )
    );

    const ownerDb = storage.owner || {};
    const selfDb = storage.self && typeof storage.self === "object" ? storage.self : null;
    const worldDb = storage.world || {};
    const sessDb = storage.sessions || {};
    const wsDb =
      storage.workspaces && typeof storage.workspaces === "object" ? storage.workspaces : null;

    auditSummarySlot = el("div", { className: "storage-audit-strip mt-3" });
    renderEncryptionAuditStrip(auditSummarySlot, latestEncryptionAudit);

    const storageCard = el(
      "div",
      { className: "card" },
      el(
        "div",
        { className: "section-header" },
        el("h4", { className: "section-title" }, "存储与加密状态"),
        badge(`总计 ${formatBytes(storage.total_bytes)}`, "badge-mono")
      ),
      el(
        "div",
        { className: "table-wrap" },
        el(
          "table",
          { className: "data-table" },
          el(
            "thead",
            null,
            el(
              "tr",
              null,
              el("th", { text: "安全区 / 数据库" }),
              el("th", { text: "DB 体积" }),
              el("th", { text: "WAL / SHM" }),
              el("th", { text: "加密状态" })
            )
          ),
          el(
            "tbody",
            null,
            storageRow("Zone 2 · owner.sqlite3", ownerDb),
            selfDb ? storageRow("Self · self.sqlite3", selfDb) : null,
            storageRow("Zone 0 · world.sqlite3", worldDb),
            el(
              "tr",
              null,
              el("td", null, el("span", { className: "mono", text: `Zone 1 · sessions (${formatInt(sessDb.count)} 库)` })),
              el("td", { className: "mono", text: formatBytes(sessDb.db_bytes) }),
              el("td", { className: "mono text-xs muted", text: `${formatBytes(sessDb.wal_bytes)} / ${formatBytes(sessDb.shm_bytes)}` }),
              el("td", null, sessionsEncryptionBadge(sessDb))
            ),
            wsDb
              ? el(
                  "tr",
                  null,
                  el("td", null, el("span", { className: "mono", text: `Workspaces (V2) · workspaces (${formatInt(wsDb.count)} 库)` })),
                  el("td", { className: "mono", text: formatBytes(wsDb.db_bytes) }),
                  el("td", { className: "mono text-xs muted", text: `${formatBytes(wsDb.wal_bytes)} / ${formatBytes(wsDb.shm_bytes)}` }),
                  el("td", null, sessionsEncryptionBadge(wsDb))
                )
              : null
          )
        )
      ),
      auditSummarySlot,
      el("div", { className: "text-xs muted mono mt-2 truncate", title: storage.data_dir || "", text: `Data Dir: ${storage.data_dir || "--"}` })
    );

    // 4. Pipeline & LLM Router + Safe Admin Actions Toolbar
    const pipelineCard = el(
      "div",
      { className: "card mt-4" },
      el(
        "div",
        { className: "section-header" },
        el("h4", { className: "section-title" }, "后台任务与模型路由"),
        badge(
          pipeline.background_workers_enabled ? "Background Workers 运行中" : "Workers 未启用 (Standalone)",
          pipeline.background_workers_enabled ? "badge-ok" : "badge-info"
        )
      ),
      el(
        "div",
        { className: "grid-4 mb-3" },
        miniStat("Embed 队列深度", formatInt(pipeline.embed_queue_depth), pipeline.embedding_model || "gemini-embedding-2"),
        miniStat("Archive 队列深度", formatInt(pipeline.archive_queue_depth), `待归档批次: ${formatInt(owner.archive_pending_count)}`),
        miniStat(
          router.hermes_configured ? "Hermes 主路由" : "Hermes 可选主路由",
          router.hermes_configured ? (router.hermes_healthy ? "Healthy" : "Degraded") : "未启用",
          router.hermes_configured
            ? `${router.hermes_model || "hermes"}${router.hermes_reasoning_effort ? `/${router.hermes_reasoning_effort}` : ""} · Z2 ${formatInt(router.primary_calls)} / Z1 ${formatInt(router.isolated_calls)} / Failover ${formatInt(router.failover_count)}`
            : `Primary ${formatInt(router.primary_calls)} / Failover ${formatInt(router.failover_count)}`
        ),
        miniStat(
          router.hermes_configured ? "私人区备用生成" : "私人区生成",
          router.agy_cli
            ? (router.agy_cli.busy ? "AGY CLI 处理中" : "AGY CLI 按需唤醒")
            : router.fallback_backend || "Vertex",
          router.agy_cli
            ? `${formatInt(router.agy_cli.busy)} 忙 · ${formatInt(router.agy_cli.pending)} 等待 · 成功 ${formatInt(router.agy_cli.successes)} · 失败 ${formatInt(router.agy_cli.failures)}`
            : `私人区备用调用 ${formatInt(router.owner_fallback_calls ?? router.fallback_calls)} 次`
        )
      ),
      el(
        "div",
        { className: "flex flex-wrap items-center gap-3 text-xs secondary mb-3" },
        el("span", { text: `私人区备用 ${router.fallback_backend || "Vertex"}` }),
        el("span", { text: `会话备用 ${router.zone1_fallback_backend || "Vertex"} · ${formatInt(router.session_fallback_calls || 0)} 次` }),
        el("span", { text: router.zone1_isolated_hermes
          ? `会话隔离主路由 ${router.zone1_isolated_model} · ${router.zone1_isolated_healthy ? "可用" : "冷却中"}`
          : "会话使用备用路由" }),
        router.last_primary_error ? el("span", { text: router.last_primary_error === "hermes_monthly_allowance"
          ? "上次私人区主路由错误 · 第三方应用月度额度已用尽"
          : `上次私人区主路由错误 · ${router.last_primary_error}` }) : null,
        router.agy_cli?.last_error ? el("span", { text: `上次 AGY 错误 · ${router.agy_cli.last_error}` }) : null,
        el("span", { text: `最近导出 Markdown: ${formatTimestamp(pipeline.last_export_at)}` }),
        el("span", { text: `最近本地备份校验 ${formatTimestamp(pipeline.last_backup_at)}` }),
        el("span", { text: `最近 Drive 备份上传 ${formatTimestamp(pipeline.last_backup_upload_at)}` }),
        pipeline.backup_drive_status
          ? badge(backupDeliveryLabel(pipeline.backup_drive_status), backupDeliveryStyle(pipeline.backup_drive_status))
          : null,
        pipeline.backup_retry_at
          ? el("span", { text: `下次上传重试 ${formatTimestamp(pipeline.backup_retry_at)}` })
          : null,
        pipeline.last_export_error ? badge(`导出失败 ${pipeline.last_export_error}`, "badge-warn") : null,
        pipeline.last_backup_error ? badge(`本地备份失败 ${pipeline.last_backup_error}`, "badge-warn") : null,
        el("span", { text: `运行时长: ${formatUptime(data.uptime_seconds)}` }),
        router.last_primary_error
          ? badge(`Z2主路由告警: ${truncateText(router.last_primary_error, 48)}`, "badge-warn")
          : null,
        router.last_isolated_error
          ? badge(`Z1隔离路由告警: ${truncateText(router.last_isolated_error, 48)}`, "badge-warn")
          : null
      ),
      buildActionsToolbar()
    );

    container.appendChild(kpiGrid);
    container.appendChild(el("section", { className: "activity-slot mb-4", hidden: true }));
    updateActivity();
    container.appendChild(worldStrip);
    container.appendChild(clientCard);
    container.appendChild(el("div", { className: "grid-2" }, snapshotCard, storageCard));
    container.appendChild(pipelineCard);
  }

  function buildActionsToolbar() {
    backfillLimit = loadOverviewPrefs().backfillLimit;
    const makeBackfillAction = () => ({
      id: "backfill",
      label: "触发向量 Backfill",
      desc: `批量补全各区（Zone 2 Owner / Self / Zone 0 World / Zone 1 Sessions / Workspaces V2）每区最多 ${backfillLimit} 条未完成 768d 语义向量的记忆卡片（只补向量，不修改文本，严格物理隔离缓存）。`,
      endpoint: "/api/actions/backfill",
      payload: { limit: backfillLimit },
    });

    const otherActions = [
      {
        id: "export",
        label: "导出可读 Markdown",
        desc: "单向导出当前记忆库到 Antigravity_Memory_Export（绝不触碰旧版 Antigravity_Memory 目录）。",
        endpoint: "/api/actions/export",
        payload: undefined,
      },
      {
        id: "backup",
        label: "执行加密冷备",
        desc: "使用 SQLite VACUUM INTO 创建加密一致性冷备快照到 Hakimi_Memory_Backup。",
        endpoint: "/api/actions/backup",
        payload: undefined,
      },
      {
        id: "invalidate-index",
        label: "刷新检索快照索引",
        desc: "清空内存 FTS5 与向量缓存并在下次检索时立即重建最新快照（只读内存操作）。",
        endpoint: "/api/actions/invalidate-index",
        payload: undefined,
      },
    ];

    const wrap = el("div", { style: { borderTop: "1px solid var(--border-subtle)", paddingTop: "14px" } });
    const confirmSlot = el("div");

    const renderConfirmBar = () => {
      clear(confirmSlot);
      if (!pendingConfirmAction) return;
      const act = pendingConfirmAction;
      const execBtn = el("button", {
        type: "button",
        className: "btn btn-primary btn-sm",
        text: `确认执行：${act.label}`,
        onClick: async () => {
          execBtn.disabled = true;
          execBtn.textContent = "执行中...";
          try {
            const reqPayload = act.id === "backfill" ? { limit: backfillLimit } : act.payload;
            const res = await api.post(act.endpoint, reqPayload);
            const detail = summarizeActionResult(act.id, res);
            const pendingDrive = ["failed", "missing_oauth"].includes(res.result?.drive_status);
            showToast(`${act.label} · ${detail}`, pendingDrive ? "warn" : "ok", 5000);
            pendingConfirmAction = null;
            renderConfirmBar();
            await load(false);
            if (typeof onDataMutated === "function") onDataMutated();
          } catch (err) {
            showToast(`${act.label}失败：${err.message}`, "error", 5500);
            execBtn.disabled = false;
            execBtn.textContent = `确认执行：${act.label}`;
          }
        },
      });
      const cancelBtn = el("button", {
        type: "button",
        className: "btn btn-sm",
        text: "取消",
        onClick: () => {
          pendingConfirmAction = null;
          renderConfirmBar();
        },
      });

      confirmSlot.appendChild(
        el(
          "div",
          { className: "confirm-bar" },
          el("div", { className: "text-sm" }, el("strong", { text: `待确认操作：${act.label} — ` }), act.desc),
          el("div", { className: "flex items-center gap-2" }, cancelBtn, execBtn)
        )
      );
    };

    const limitSelect = el(
      "select",
      {
        id: "overview-backfill-limit",
        className: "select select-xs mono",
        "aria-label": "向量 Backfill 批处理条数上限",
        onChange: () => {
          backfillLimit = sanitizeBackfillLimit(limitSelect.value, 32);
          limitSelect.value = String(backfillLimit);
          updateOverviewPrefs({ backfillLimit });
          if (pendingConfirmAction && pendingConfirmAction.id === "backfill") {
            pendingConfirmAction = makeBackfillAction();
            renderConfirmBar();
          }
        },
      },
      ...ALLOWED_BACKFILL_LIMITS.map((n) =>
        el("option", { value: String(n), selected: n === backfillLimit, text: `${n} 条` })
      )
    );
    limitSelect.value = String(backfillLimit);

    const backfillGroup = el(
      "div",
      { className: "action-backfill-group" },
      el("button", {
        type: "button",
        className: "btn btn-sm",
        text: "触发向量 Backfill",
        onClick: () => {
          pendingConfirmAction = makeBackfillAction();
          renderConfirmBar();
        },
      }),
      el("label", { for: "overview-backfill-limit", className: "text-xs muted", text: "上限" }),
      limitSelect
    );

    const toolbar = el(
      "div",
      { className: "action-toolbar" },
      el("span", { className: "text-xs muted", style: { fontWeight: "600", marginRight: "4px" }, text: "安全运维动作:" }),
      backfillGroup,
      ...otherActions.map((act) =>
        el("button", {
          type: "button",
          className: "btn btn-sm",
          text: act.label,
          onClick: () => {
            pendingConfirmAction = act;
            renderConfirmBar();
          },
        })
      )
    );

    wrap.appendChild(toolbar);
    wrap.appendChild(confirmSlot);
    renderConfirmBar();
    return wrap;
  }

  function reset() {
    loadReq.cancel();
    pendingConfirmAction = null;
    lastData = null;
    auditSummarySlot = null;
    latestEncryptionAudit = null;
    if (refreshBtn) refreshBtn.disabled = false;
    clear(container);
  }

  return { load, updateActivity, reset };
}

function backupDeliveryLabel(status) {
  return {
    disabled: "Drive 上传已关闭",
    missing_oauth: "缺少 OAuth 文件，尚未上传",
    failed: "Drive 上传失败",
    uploaded: "Drive 已上传",
  }[status] || "Drive 上传状态未知";
}

function backupDeliveryStyle(status) {
  if (status === "uploaded") return "badge-ok";
  return status === "disabled" ? "badge-info" : "badge-warn";
}

function summarizeActionResult(actionId, res) {
  if (!res) return "OK";
  if (actionId === "backfill") {
    const bz = res.by_zone && typeof res.by_zone === "object" ? res.by_zone : null;
    const zoneInfo = bz
      ? `（Owner ${bz.owner ?? 0} / Self ${bz.self ?? 0} / World ${bz.world ?? 0} / Sessions ${bz.sessions ?? 0} / Workspaces ${bz.workspaces ?? 0}）`
      : "";
    return `已补全 ${res.updated ?? 0} 条${zoneInfo}，剩余 ${res.remaining ?? 0} 条`;
  }
  if (actionId === "invalidate-index") {
    const docs = res.snapshot_stats?.total_docs;
    return docs !== undefined ? `快照已刷新（${docs} 文档）` : "索引已失效并重建";
  }
  if (actionId === "backup" && res.result) {
    const local = res.result.verified ? "本地校验通过" : "本地校验未通过";
    return `${local}，${backupDeliveryLabel(res.result.drive_status)}`;
  }
  if (res.result && typeof res.result === "object") {
    const keys = Object.entries(res.result)
      .filter(([, v]) => typeof v !== "object" || v === null)
      .slice(0, 3)
      .map(([k, v]) => `${k}=${v}`);
    if (keys.length) return keys.join(", ");
  }
  return "执行成功";
}

function kpiCard({ zoneClass, label, tag, value, meta = [], warnMeta = false }) {
  return el(
    "div",
    { className: `kpi-card ${zoneClass || ""}` },
    el(
      "div",
      { className: "kpi-label" },
      el("span", { text: label }),
      tag ? badge(tag, warnMeta ? "badge-warn" : "") : null
    ),
    el("div", { className: "kpi-value", text: value }),
    el(
      "div",
      { className: "kpi-meta" },
      ...meta.map((m) =>
        el("span", {
          className: warnMeta && (m.includes("失败") || m.includes("待确认")) ? "badge badge-warn" : "",
          text: m,
        })
      )
    )
  );
}

function miniStat(label, value, sub) {
  return el(
    "div",
    { className: "client-pill" },
    el("div", { className: "text-xs muted", text: label }),
    el("div", { style: { fontWeight: "700", fontSize: "15px" }, text: value }),
    el("div", { className: "text-xs muted mono truncate", title: sub || "", text: sub || "" })
  );
}

function sessionsEncryptionBadge(sessDb) {
  if (sessDb?.encrypted === true) {
    return badge("Fernet 已验证", "badge-ok");
  }
  if (sessDb?.encrypted === false) {
    return badge("未加密", "badge-warn");
  }
  return badge(
    "以体检加密审计为准",
    "",
    "存储汇总未直接提供 Zone 1 加密标记，请参考健康体检加密审计汇总"
  );
}

function renderEncryptionAuditStrip(slot, audit) {
  if (!slot) return;
  clear(slot);
  if (!audit) {
    slot.appendChild(
      el("span", {
        className: "text-xs muted",
        text: "体检加密审计：打开「健康体检」后自动汇总 fernet_blobs_verified / non_fernet_blobs。",
      })
    );
    return;
  }
  slot.appendChild(el("span", { className: "text-xs muted", text: "体检加密审计:" }));
  if (audit.fernet_blobs_verified !== null) {
    const okVerified = audit.non_fernet_blobs === 0 && audit.fernet_blobs_verified > 0;
    slot.appendChild(
      badge(
        `fernet_blobs_verified: ${formatInt(audit.fernet_blobs_verified)}`,
        okVerified ? "badge-ok badge-mono" : "badge-mono"
      )
    );
  }
  if (audit.non_fernet_blobs !== null) {
    slot.appendChild(
      badge(
        `non_fernet_blobs: ${formatInt(audit.non_fernet_blobs)}`,
        audit.non_fernet_blobs > 0 ? "badge-error badge-mono" : "badge-ok badge-mono"
      )
    );
  }
  if (audit.session_dbs_checked !== null) {
    const failed = audit.session_dbs_failed ?? 0;
    slot.appendChild(
      badge(
        `会话库完整性: ${formatInt(audit.session_dbs_checked)} 库 (${failed > 0 ? `${formatInt(failed)} 异常` : "正常"})`,
        failed > 0 ? "badge-error badge-mono" : "badge-mono"
      )
    );
  }
  if (audit.workspace_dbs_checked !== null && audit.workspace_dbs_checked !== undefined) {
    const wsFailed = audit.workspace_dbs_failed ?? 0;
    slot.appendChild(
      badge(
        `工作区库完整性: ${formatInt(audit.workspace_dbs_checked)} 库 (${wsFailed > 0 ? `${formatInt(wsFailed)} 异常` : "正常"})`,
        wsFailed > 0 ? "badge-error badge-mono" : "badge-mono"
      )
    );
  }
}

function storageRow(name, info) {
  const encrypted = info?.encrypted;
  return el(
    "tr",
    null,
    el("td", null, el("span", { className: "mono", text: name })),
    el("td", { className: "mono", text: info?.exists === false ? "未创建" : formatBytes(info?.db_bytes) }),
    el("td", { className: "mono text-xs muted", text: `${formatBytes(info?.wal_bytes)} / ${formatBytes(info?.shm_bytes)}` }),
    el(
      "td",
      null,
      encrypted === true
        ? badge("Fernet 已验证", "badge-ok")
        : encrypted === false
        ? badge("未加密 / 空库", "badge-warn")
        : badge("以体检加密审计为准", "")
    )
  );
}

/* ==========================================================================
   Checkup Tab + Safe Supersede Duplicate Fact Modal (Dry-Run -> Confirm)
   ========================================================================== */

export function createCheckupController({
  api,
  onOpenEvidence,
  onHealthUpdate,
  onDataMutated = null,
  onModalOpenChange = null,
}) {
  const container = document.getElementById("checkup-content");
  const rerunBtn = document.getElementById("checkup-rerun-btn");
  const modal = document.getElementById("supersede-modal");
  const modalCard = modal ? modal.querySelector(".modal-card") : null;
  const modalBody = document.getElementById("supersede-modal-body");
  const modalFooter = document.getElementById("supersede-modal-footer");
  const modalCloseBtn = document.getElementById("supersede-modal-close");

  const loadReq = createLatestRequest();
  const dryRunReq = createLatestRequest();
  const modalTrap = modalCard
    ? createFocusTrap(modalCard, {
        initialFocus: modalCloseBtn || "#supersede-modal-close",
        returnFocus: true,
      })
    : null;
  const expandedChecks = new Set();

  if (rerunBtn) {
    rerunBtn.addEventListener("click", () => load(true));
  }
  if (modalCloseBtn) {
    modalCloseBtn.addEventListener("click", closeSupersedeModal);
  }
  if (modal) {
    modal.addEventListener("click", (ev) => {
      if (ev.target === modal) closeSupersedeModal();
    });
  }

  function closeSupersedeModal() {
    const wasOpen = Boolean(modal && !modal.hidden);
    dryRunReq.cancel();
    if (modal) modal.hidden = true;
    if (modalTrap) modalTrap.deactivate();
    clear(modalBody);
    clear(modalFooter);
    if (wasOpen && typeof onModalOpenChange === "function") {
      onModalOpenChange(false);
    }
  }

  async function load(manual = false) {
    if (!container) return;
    const req = loadReq.begin();
    if (rerunBtn) rerunBtn.disabled = true;
    clear(container);
    container.appendChild(
      el("div", { className: "loading-box" }, el("span", { className: "spinner" }), "正在扫描三区 SQLite、双时态事实与图谱完整性...")
    );
    try {
      const report = await api.get("/api/checkup", null, { signal: req.signal });
      if (req.isStale()) return;
      publishEncryptionAudit(report);
      if (typeof onHealthUpdate === "function") onHealthUpdate(report);
      render(report);
      if (manual) {
        const level = report.status === "healthy" ? "ok" : report.status === "critical" ? "error" : "warn";
        showToast(`体检完成，健康评分 ${report.health_score} 分`, level, 2400);
      }
    } catch (err) {
      if (req.isStale() || isAbortError(err)) return;
      clear(container);
      container.appendChild(
        el(
          "div",
          { className: "alert alert-error items-center justify-between flex-wrap" },
          el("span", { text: `健康体检失败：${err.message}` }),
          el("button", {
            type: "button",
            className: "btn btn-sm",
            text: "重试",
            onClick: () => load(manual),
          })
        )
      );
    } finally {
      if (!req.isStale() && rerunBtn) rerunBtn.disabled = false;
    }
  }

  function render(report) {
    clear(container);
    const counts = report.summary_counts || {};
    const checks = Array.isArray(report.checks) ? report.checks : [];
    const contradictions = Array.isArray(report.contradictions) ? report.contradictions : [];

    const flags = checks.filter(c => c.status !== "ok");
    const passed = checks.filter(c => c.status === "ok");
    flags.sort((a, b) => Number(b.status === "critical") - Number(a.status === "critical")
      || b.score_penalty - a.score_penalty);
    const attention = flags.length > 0 || contradictions.length > 0;
    const summary = flags.length
      ? `${formatInt(flags.length)} 项检查需要关注`
      : contradictions.length ? "有待核对的事实" : checks.length ? "全部检查通过" : "暂无体检结果";
    const hero = el("div", { className: "card mb-4 checkup-hero" },
      renderHealthGauge(report.health_score, report.status),
      el("div", { className: "health-summary" },
        el("h3", { text: summary }),
        el("div", { className: "health-totals" },
          counts.critical ? badge("严重 " + formatInt(counts.critical), "badge-error") : null,
          counts.warn ? badge("告警 " + formatInt(counts.warn), "badge-warn") : null,
          contradictions.length ? badge("冲突候选 " + formatInt(contradictions.length) + " 对", "badge-warn") : null,
          el("span", { text: `通过 ${formatInt(passed.length)} / ${formatInt(counts.total_checks ?? checks.length)}` }),
          el("span", { text: `问题记录 ${formatInt(counts.total_issues)} 条` })),
        el("time", { text: "检查于 " + formatTimestamp(report.generated_at) })),
      el("p", { className: "health-note", text: "体检只读取数据。处理重复或冲突事实前可以预览影响，原话始终保留。" }));
    container.appendChild(hero);

    const list = el("div", { className: "flex-col gap-3 check-findings" });
    // Keep the rest of the findings reachable even when there are many pairs.
    flags.forEach((chk, i) => list.append(renderCheckCard(chk, i, i === 0 && !contradictions.length)));
    if (flags.length) container.append(list);
    if (contradictions.length) container.append(renderContradictionsSection(contradictions));
    if (passed.length) {
      const good = el("details", { className: "check-passed", open: !attention },
        el("summary", { text: `已通过的检查 · ${formatInt(passed.length)}` }));
      passed.forEach((chk, i) => good.append(renderCheckCard(chk, i + flags.length)));
      container.append(good);
    }
  }

  function renderContradictionsSection(contradictions) {
    const count = contradictions.length;
    const header = el(
      "div",
      { className: "section-header" },
      el(
        "div",
        { className: "flex items-center gap-2 flex-wrap" },
        el("h4", { className: "section-title", text: "双时态冲突裁决" }),
        badge("待核对 " + formatInt(count) + " 对", "badge-warn")
      )
    );

    const pairCards = contradictions.map((pair) => {
      const older = pair.older_fact || pair.duplicate_fact || {};
      const newer = pair.newer_fact || pair.canonical_fact || {};
      const olderId = String(older.id || "");
      const newerId = String(newer.id || "");
      const sharedEnts = Array.isArray(pair.shared_entities) ? pair.shared_entities : [];
      const kindLabel =
        pair.conflict_kind === "polarity"
          ? "状态极性冲突 (polarity)"
          : pair.conflict_kind === "exclusive_value"
            ? "单值属性冲突 (exclusive_value)"
            : String(pair.conflict_kind || "conflict");
      const simText = pair.similarity !== undefined ? formatPct(pair.similarity, 1) : "--";
      const olderEvs = Array.isArray(older.evidence_event_ids) ? older.evidence_event_ids : [];
      const newerEvs = Array.isArray(newer.evidence_event_ids) ? newer.evidence_event_ids : [];

      const resolveBtn = el("button", {
        type: "button",
        className: "btn btn-primary btn-sm",
        disabled: !olderId || !newerId,
        text: "预览裁决 / Supersede 旧事实",
        onClick: () => openSupersedeDryRun(olderId, newerId, { allowKeepBoth: false }),
      });

      return el(
        "div",
        { className: "card card-compact contradiction-pair-card flex-col gap-3" },
        el(
          "div",
          { className: "flex items-center justify-between flex-wrap gap-2" },
          el(
            "div",
            { className: "flex items-center gap-2 flex-wrap" },
            badge(kindLabel, "badge-warn"),
            badge(`相关度 ${simText}`, "badge-mono"),
            ...sharedEnts.map((ent) => badge(`@${ent}`, "badge-accent"))
          ),
          resolveBtn
        ),
        el(
          "div",
          { className: "contradiction-detail-banner text-sm" },
          el("strong", { text: "冲突信号：" }),
          el("span", { text: String(pair.conflict_detail || "检测到同一实体主题下存在互斥的活跃事实陈述。") })
        ),
        el(
          "div",
          { className: "grid-2" },
          el(
            "div",
            { className: "card card-compact contradiction-side contradiction-side--older flex-col gap-1" },
            el(
              "div",
              { className: "flex items-center justify-between gap-2 flex-wrap" },
              badge("旧活跃事实 · 建议标记 Superseded", "badge-warn"),
              el("span", { className: "mono text-xs muted", text: olderId || "--" })
            ),
            el("div", { style: { fontWeight: "650" }, text: older.topic || "(无主题)" }),
            el("div", { className: "text-xs secondary", style: { whiteSpace: "pre-wrap" }, text: older.text || "--" }),
            el(
              "div",
              { className: "text-xs muted mono mt-1" },
              `生效: ${formatTimestamp(older.valid_from)} · 更新: ${formatTimestamp(older.updated_at)}`
            ),
            olderEvs.length > 0
              ? el(
                  "div",
                  { className: "flex flex-wrap items-center gap-1 mt-1" },
                  el("span", { className: "text-xs muted", text: "证据:" }),
                  ...olderEvs.slice(0, 4).map((eid) => evidenceChip(eid, onOpenEvidence))
                )
              : null
          ),
          el(
            "div",
            { className: "card card-compact contradiction-side contradiction-side--newer flex-col gap-1" },
            el(
              "div",
              { className: "flex items-center justify-between gap-2 flex-wrap" },
              badge("新活跃事实 · 建议保留 Canonical", "badge-ok"),
              el("span", { className: "mono text-xs muted", text: newerId || "--" })
            ),
            el("div", { style: { fontWeight: "650" }, text: newer.topic || "(无主题)" }),
            el("div", { className: "text-xs secondary", style: { whiteSpace: "pre-wrap" }, text: newer.text || "--" }),
            el(
              "div",
              { className: "text-xs muted mono mt-1" },
              `生效: ${formatTimestamp(newer.valid_from)} · 更新: ${formatTimestamp(newer.updated_at)}`
            ),
            newerEvs.length > 0
              ? el(
                  "div",
                  { className: "flex flex-wrap items-center gap-1 mt-1" },
                  el("span", { className: "text-xs muted", text: "证据:" }),
                  ...newerEvs.slice(0, 4).map((eid) => evidenceChip(eid, onOpenEvidence))
                )
              : null
          )
        )
      );
    });

    return el(
      "div",
      { className: "card mb-4 flex-col gap-3", dataset: { section: "contradiction-detector" } },
      header,
      ...pairCards
    );
  }

  function renderCheckCard(chk, idx, firstFlag = false) {
    const isExpanded = expandedChecks.has(chk.id) || firstFlag;
    const dismissedItems =
      chk.id === "duplicate_facts" && Array.isArray(chk.dismissed_items)
        ? chk.dismissed_items
        : [];
    const safeId = String(chk.id || `check_${idx}`).replace(/[^a-zA-Z0-9_-]/g, "_");
    const bodyId = `check-card-body-${idx}-${safeId}`;
    const body = el("div", { id: bodyId, className: "check-card-body", hidden: !isExpanded });
    const caret = el("span", { className: "mono text-xs muted", text: isExpanded ? "收起 ▲" : "展开 ▼" });

    let header;
    const toggle = () => {
      const next = body.hidden;
      body.hidden = !next;
      header.setAttribute("aria-expanded", next ? "true" : "false");
      caret.textContent = next ? "收起 ▲" : "展开 ▼";
      if (next) expandedChecks.add(chk.id);
      else expandedChecks.delete(chk.id);
    };

    header = el(
      "button",
      {
        type: "button",
        role: "button",
        tabindex: "0",
        "aria-expanded": isExpanded ? "true" : "false",
        "aria-controls": bodyId,
        className: "check-card-header",
        onClick: toggle,
        onKeydown: (ev) => {
          if (ev.key === "Enter" || ev.key === " ") {
            ev.preventDefault();
            toggle();
          }
        },
      },
      el(
        "div",
        { className: "flex items-center gap-2 flex-wrap" },
        badge(({ ok: "通过", warn: "告警", critical: "严重" })[chk.status] || "待核对", statusToBadgeClass(chk.status)),
        el("strong", { text: chk.title || chk.id, title: chk.id }),
        chk.can_autofix && chk.count ? badge("可预览合并", "badge-accent") : null,
        dismissedItems.length > 0 ? badge(`已忽略 ${formatInt(dismissedItems.length)} 对`, "badge-muted") : null
      ),
      el(
        "div",
        { className: "flex items-center gap-2" },
        chk.count ? el("span", { className: "text-sm secondary", text: `${formatInt(chk.count)} 条记录` }) : null,
        chk.score_penalty > 0 ? badge(`−${chk.score_penalty} 分`, "badge-error badge-mono") : null,
        caret
      )
    );

    body.appendChild(
      el("p", { className: "text-sm secondary mt-3 mb-3", text: chk.summary || "无补充说明。" })
    );

    // Metrics strip if present
    if (chk.metrics && typeof chk.metrics === "object" && Object.keys(chk.metrics).length > 0) {
      const mRow = el("div", { className: "flex flex-wrap gap-2 mb-3" });
      for (const [k, v] of Object.entries(chk.metrics)) {
        const displayVal =
          typeof v === "object" && v !== null ? JSON.stringify(v) : String(v);
        mRow.appendChild(badge(`${k}: ${displayVal}`, "badge-mono"));
      }
      body.appendChild(el("details", { className: "check-metrics" },
        el("summary", { text: "检查指标 · " + chk.id }), mRow));
    }

    // Detail table
    const items = Array.isArray(chk.items) ? chk.items : [];
    if (items.length && chk.id === "duplicate_facts") {
      body.appendChild(renderDuplicateFactsTable(items));
    } else if (items.length) {
      body.appendChild(renderGenericCheckItemsTable(items));
    }

    if (dismissedItems.length > 0) {
      body.appendChild(renderDismissedDuplicatesDrawer(dismissedItems));
    }

    return el("div", { className: "check-card", dataset: { check: chk.id, status: chk.status } }, header, body);
  }

  function renderDismissedDuplicatesDrawer(dismissedItems) {
    const list = el("div", { className: "check-dismissed-list" });
    for (const item of dismissedItems) {
      const factAId = String(item.fact_a_id || "");
      const factBId = String(item.fact_b_id || "");
      const factATopic = String(item.fact_a_topic || "(无主题)");
      const factBTopic = String(item.fact_b_topic || "(无主题)");

      const undoBtn = el("button", {
        type: "button",
        className: "btn btn-sm check-undismiss-btn",
        disabled: !factAId || !factBId,
        text: "撤销忽略",
        onClick: async () => {
          undoBtn.disabled = true;
          undoBtn.textContent = "撤销中...";
          try {
            await api.post("/api/checkup/undismiss-duplicate", {
              fact_id_a: factAId,
              fact_id_b: factBId,
            });
            expandedChecks.add("duplicate_facts");
            showToast("已撤销忽略，重新纳入重复事实检测", "ok", 4000);
            await load(false);
            if (typeof onDataMutated === "function") onDataMutated();
          } catch (err) {
            showToast(`撤销忽略失败：${err.message}`, "error", 5500);
            undoBtn.disabled = false;
            undoBtn.textContent = "撤销忽略";
          }
        },
      });

      list.appendChild(
        el(
          "div",
          {
            className: "check-dismissed-row",
            dataset: { factAId, factBId },
          },
          el(
            "div",
            { className: "check-dismissed-pair" },
            el(
              "div",
              { className: "check-dismissed-facts" },
              el(
                "span",
                { className: "check-dismissed-fact" },
                el("strong", { text: factATopic }),
                el("span", { className: "mono text-xs muted", text: factAId }),
                item.fact_a_active === false ? badge("已过时", "badge-error") : null
              ),
              el("span", { className: "check-dismissed-sep", text: "↔" }),
              el(
                "span",
                { className: "check-dismissed-fact" },
                el("strong", { text: factBTopic }),
                el("span", { className: "mono text-xs muted", text: factBId }),
                item.fact_b_active === false ? badge("已过时", "badge-error") : null
              )
            ),
            el(
              "div",
              { className: "check-dismissed-meta mono" },
              el("span", { text: `确认于 ${formatTimestamp(item.created_at)}` }),
              item.reason ? el("span", { text: `原因: ${item.reason}` }) : null
            )
          ),
          undoBtn
        )
      );
    }

    return el(
      "details",
      { className: "check-dismissed-details" },
      el("summary", {
        className: "check-dismissed-summary",
        text: `已确认均有效 · 非重复 (${dismissedItems.length} 对)`,
      }),
      list
    );
  }

  function renderDuplicateFactsTable(items) {
    const tbody = el("tbody");
    for (const item of items) {
      const dupId = item.duplicate_fact_id;
      const canId = item.canonical_fact_id;
      const sim = item.similarity !== undefined ? formatPct(item.similarity, 1) : "--";

      const actionBtn = el("button", {
        type: "button",
        className: "btn btn-primary btn-sm",
        text: "预览合并 (Dry-Run)",
        onClick: () => openSupersedeDryRun(dupId, canId),
      });

      const keepBothBtn = el("button", {
        type: "button",
        className: "btn btn-keep-both btn-sm",
        text: "均有效 (非重复)",
        title: "两条事实均不过时、互不替代：永久保留双活跃状态并忽略此重复告警（可在体检页随时撤销）",
        disabled: !dupId || !canId,
        onClick: async () => {
          actionBtn.disabled = true;
          keepBothBtn.disabled = true;
          keepBothBtn.textContent = "正在标记...";
          try {
            await api.post("/api/checkup/dismiss-duplicate", {
              fact_id_a: dupId,
              fact_id_b: canId,
              reason: "user_keep_both",
            });
            expandedChecks.add("duplicate_facts");
            showToast("已确认两条事实均有效（非重复），保持双活跃并清除此告警", "ok", 5000);
            await load(false);
            if (typeof onDataMutated === "function") onDataMutated();
          } catch (err) {
            showToast(`标记均有效失败：${err.message}`, "error", 5500);
            actionBtn.disabled = false;
            keepBothBtn.disabled = false;
            keepBothBtn.textContent = "均有效 (非重复)";
          }
        },
      });

      tbody.appendChild(
        el(
          "tr",
          null,
          el(
            "td",
            null,
            el("div", { className: "flex items-center gap-1 mb-1" }, badge(item.match_type || "dup", "badge-warn"), badge(`相似度 ${sim}`, "badge-mono")),
            el("div", { className: "mono text-xs muted", text: `待过时: ${dupId}` }),
            el("div", { className: "text-sm", style: { fontWeight: "600" }, text: item.duplicate_topic || "(无主题)" }),
            el("div", { className: "text-xs secondary", text: truncateText(item.duplicate_text, 120) }),
            el("div", { className: "text-xs muted mt-1", text: `heat=${item.duplicate_heat ?? 0} · 证据=${item.duplicate_evidence_count ?? 0}` })
          ),
          el(
            "td",
            null,
            el("div", { className: "mono text-xs muted", text: `保留主事实: ${canId}` }),
            el("div", { className: "text-sm", style: { fontWeight: "600" }, text: item.canonical_topic || "(无主题)" }),
            el("div", { className: "text-xs secondary", text: truncateText(item.canonical_text, 120) }),
            el("div", { className: "text-xs muted mt-1", text: `heat=${item.canonical_heat ?? 0} · 证据=${item.canonical_evidence_count ?? 0}` })
          ),
          el("td", { className: "text-right" }, el("div", { className: "dup-actions" }, actionBtn, keepBothBtn))
        )
      );
    }

    return el(
      "div",
      { className: "table-wrap" },
      el(
        "table",
        { className: "data-table" },
        el(
          "thead",
          null,
          el(
            "tr",
            null,
            el("th", { text: "重复事实 (将被标记 Superseded)" }),
            el("th", { text: "主事实 (Canonical 保留)" }),
            el("th", { className: "text-right", text: "安全操作" })
          )
        ),
        tbody
      )
    );
  }

  function renderGenericCheckItemsTable(items) {
    const sampleKeys = [];
    for (const row of items.slice(0, 10)) {
      if (row && typeof row === "object") {
        for (const k of Object.keys(row)) {
          if (!sampleKeys.includes(k)) sampleKeys.push(k);
        }
      }
    }
    const cols = sampleKeys.slice(0, 7);

    const tbody = el("tbody");
    for (const row of items) {
      if (!row || typeof row !== "object") {
        tbody.appendChild(el("tr", null, el("td", { text: String(row) })));
        continue;
      }
      const tr = el("tr");
      for (const col of cols) {
        const val = row[col];
        const td = el("td", { className: "text-xs" });
        if ((col === "event_id" || col === "missing_event_id") && typeof val === "string" && val) {
          td.appendChild(evidenceChip(val, onOpenEvidence));
        } else if (col === "evidence_event_ids" && Array.isArray(val)) {
          const wrap = el("div", { className: "flex flex-wrap gap-1" });
          val.slice(0, 5).forEach((evId) => wrap.appendChild(evidenceChip(evId, onOpenEvidence)));
          td.appendChild(wrap);
        } else if (typeof val === "object" && val !== null) {
          td.appendChild(el("code", { className: "mono", text: truncateText(JSON.stringify(val), 120) }));
        } else {
          td.textContent = truncateText(val ?? "--", 120);
        }
        tr.appendChild(td);
      }
      tbody.appendChild(tr);
    }

    return el(
      "div",
      { className: "table-wrap" },
      el(
        "table",
        { className: "data-table" },
        el(
          "thead",
          null,
          el("tr", null, ...cols.map((c) => el("th", { className: "mono", text: c })))
        ),
        tbody
      )
    );
  }

  async function openSupersedeDryRun(duplicateFactId, canonicalFactId, { allowKeepBoth = true } = {}) {
    if (!modal || !modalBody || !modalFooter) return;
    const wasOpen = !modal.hidden;
    const req = dryRunReq.begin();
    modal.hidden = false;
    if (!wasOpen && typeof onModalOpenChange === "function") {
      onModalOpenChange(true);
    }
    if (modalTrap) modalTrap.activate();
    clear(modalBody);
    clear(modalFooter);
    if (wasOpen && modalCloseBtn && modalCard && !modalCard.contains(document.activeElement)) {
      modalCloseBtn.focus({ preventScroll: true });
    }
    modalBody.appendChild(
      el("div", { className: "loading-box" }, el("span", { className: "spinner" }), "正在执行 Dry-Run 预览合并...")
    );

    try {
      const preview = await api.post(
        "/api/checkup/supersede-fact",
        {
          duplicate_fact_id: duplicateFactId,
          canonical_fact_id: canonicalFactId,
          dry_run: true,
        },
        { signal: req.signal }
      );
      if (req.isStale()) return;
      renderSupersedePreview(preview, duplicateFactId, canonicalFactId, { allowKeepBoth });
    } catch (err) {
      if (req.isStale() || isAbortError(err)) return;
      clear(modalBody);
      modalBody.appendChild(
        el(
          "div",
          { className: "alert alert-error items-center justify-between flex-wrap" },
          el("span", { text: `Dry-Run 预览失败：${err.message}` }),
          el("button", {
            type: "button",
            className: "btn btn-sm",
            text: "重试",
            onClick: () => openSupersedeDryRun(duplicateFactId, canonicalFactId, { allowKeepBoth }),
          })
        )
      );
      modalFooter.appendChild(
        el("button", { type: "button", className: "btn", text: "关闭", onClick: closeSupersedeModal })
      );
    }
  }

  function renderSupersedePreview(preview, duplicateFactId, canonicalFactId, { allowKeepBoth = true } = {}) {
    clear(modalBody);
    clear(modalFooter);

    const dup = preview.duplicate_fact || {};
    const can = preview.canonical_fact || {};
    const mergedEv = Array.isArray(preview.merged_evidence_ids) ? preview.merged_evidence_ids : [];
    const actions = Array.isArray(preview.actions) ? preview.actions : [];

    modalBody.appendChild(
      el(
        "div",
        { className: "alert alert-ok" },
        el("div", null,
          el("strong", { text: "Layer 0 不可变原话保护声明：" }),
          "此操作绝对不会删除或修改任何 Layer 0 原话对话（layer0_untouched = true）。仅将重复的 Layer 2 语义事实标记为 superseded_by 主事实，并保留历史可回溯性。"
        )
      )
    );

    modalBody.appendChild(
      el(
        "div",
        { className: "grid-2" },
        el(
          "div",
          { className: "card card-compact" },
          el("div", { className: "flex items-center justify-between mb-2" }, badge("将被标记过时 (Duplicate)", "badge-warn"), el("span", { className: "mono text-xs muted", text: duplicateFactId })),
          el("div", { style: { fontWeight: "600" }, text: dup.topic || "(无主题)" }),
          el("p", { className: "text-xs secondary mt-2", style: { whiteSpace: "pre-wrap" }, text: dup.text || "--" })
        ),
        el(
          "div",
          { className: "card card-compact" },
          el("div", { className: "flex items-center justify-between mb-2" }, badge("保留主事实 (Canonical)", "badge-ok"), el("span", { className: "mono text-xs muted", text: canonicalFactId })),
          el("div", { style: { fontWeight: "600" }, text: can.topic || "(无主题)" }),
          el("p", { className: "text-xs secondary mt-2", style: { whiteSpace: "pre-wrap" }, text: can.text || "--" })
        )
      )
    );

    if (mergedEv.length > 0) {
      const evRow = el("div", { className: "flex flex-wrap gap-2 items-center" });
      evRow.appendChild(el("span", { className: "text-xs muted", text: "合并保留的 Layer 0 原话证据:" }));
      mergedEv.forEach((eid) => evRow.appendChild(evidenceChip(eid, onOpenEvidence)));
      modalBody.appendChild(evRow);
    }

    if (actions.length > 0) {
      modalBody.appendChild(
        el(
          "div",
          { className: "card card-compact" },
          el("div", { className: "text-xs muted mb-2", text: "将执行的双时态变更清单 (Dry-Run Preview):" }),
          el(
            "ul",
            { style: { margin: "0", paddingLeft: "18px" }, className: "text-xs mono flex-col gap-1" },
            ...actions.map((a) => el("li", { text: String(a) }))
          )
        )
      );
    }

    const cancelBtn = el("button", {
      type: "button",
      className: "btn",
      text: "取消",
      onClick: closeSupersedeModal,
    });

    const swapBtn = el("button", {
      type: "button",
      className: "btn",
      text: "⇄ 交换保留方向",
      onClick: () => openSupersedeDryRun(canonicalFactId, duplicateFactId, { allowKeepBoth }),
    });

    let confirmBtn;
    const keepBothBtn = allowKeepBoth
      ? el("button", {
          type: "button",
          className: "btn btn-keep-both",
          text: "✓ 均有效 · 非重复 (Keep Both)",
          title: "两条事实均不过时、互不替代：永久保留双活跃状态并忽略此重复告警（可在体检页随时撤销）",
          onClick: async () => {
            confirmBtn.disabled = true;
            swapBtn.disabled = true;
            keepBothBtn.disabled = true;
            keepBothBtn.textContent = "正在标记...";
            try {
              await api.post("/api/checkup/dismiss-duplicate", {
                fact_id_a: duplicateFactId,
                fact_id_b: canonicalFactId,
                reason: "user_keep_both",
              });
              expandedChecks.add("duplicate_facts");
              showToast("已确认两条事实均有效（非重复），保持双活跃并清除此告警", "ok", 5000);
              closeSupersedeModal();
              await load(false);
              if (typeof onDataMutated === "function") onDataMutated();
            } catch (err) {
              showToast(`标记均有效失败：${err.message}`, "error", 5500);
              confirmBtn.disabled = false;
              swapBtn.disabled = false;
              keepBothBtn.disabled = false;
              keepBothBtn.textContent = "✓ 均有效 · 非重复 (Keep Both)";
            }
          },
        })
      : null;

    confirmBtn = el("button", {
      type: "button",
      className: "btn btn-primary",
      text: "确认标记过时 (Supersede Duplicate)",
      onClick: async () => {
        confirmBtn.disabled = true;
        swapBtn.disabled = true;
        if (keepBothBtn) keepBothBtn.disabled = true;
        confirmBtn.textContent = "正在提交...";
        try {
          const applied = await api.post("/api/checkup/supersede-fact", {
            duplicate_fact_id: duplicateFactId,
            canonical_fact_id: canonicalFactId,
            dry_run: false,
          });
          showToast(
            `已将 ${duplicateFactId} 标记为由 ${canonicalFactId} 替代 (Layer 0 未改动: ${applied.layer0_untouched !== false})`,
            "ok",
            5000
          );
          closeSupersedeModal();
          await load(false);
          if (typeof onDataMutated === "function") onDataMutated();
        } catch (err) {
          showToast(`合并提交失败：${err.message}`, "error", 5500);
          confirmBtn.disabled = false;
          swapBtn.disabled = false;
          if (keepBothBtn) keepBothBtn.disabled = false;
          confirmBtn.textContent = "确认标记过时 (Supersede Duplicate)";
        }
      },
    });

    modalFooter.appendChild(cancelBtn);
    modalFooter.appendChild(swapBtn);
    if (keepBothBtn) modalFooter.appendChild(keepBothBtn);
    modalFooter.appendChild(confirmBtn);
  }

  function reset() {
    loadReq.cancel();
    dryRunReq.cancel();
    expandedChecks.clear();
    latestEncryptionAudit = null;
    closeSupersedeModal();
    if (rerunBtn) rerunBtn.disabled = false;
    clear(container);
  }

  return { load, closeSupersedeModal, openSupersedeDryRun, reset };
}
