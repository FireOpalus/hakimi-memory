---
name: cloud-memory
description: 在 Antigravity 云端沙盒中通过 hakimi-memory 统一记忆中枢（HTTPS REST + Streamable HTTP MCP）无缝读写与 Mac、QQ、TG、Hermes 实时同步的跨端记忆。
---

# ☁️ 哈基米云端沙盒统一记忆 (`cloud-memory` v2)

云端沙盒已接入 DX4600 统一记忆中枢 `hakimi-memory`（公网 HTTPS 入口 `https://memory.boiser-tech.cloud`，凭证为独立作用域的 `antigravity_cloud` Bearer Token）。不再需要拉取 Google Drive `Antigravity_Memory` 或执行 `gdrive_sync.py` 双向合并（原 `Antigravity_Memory` 已冻结为只读历史档案）。

## 1. 首轮挂载 (`cloud-boot`)

在未配置本地 Mac `memory-keeper` 的云端沙盒中，若 `SessionStart` Hook 未自动注入上下文，首轮回复前静默执行：

```bash
python3 .agents/plugins/hakimi-cloud-memory/scripts/cloud_boot.py cloud-boot
```

自动刷新上次残余队列，并拉取常青《小本本》、跨端近期时间线（带 `[AGY]` / `[AGY-Cloud]` / `[QQ]` / `[TG]` / `[Voice]` / `[Hermes]` 角标）与高优先级共振提示。

## 2. 语义回忆与原话查证（优先使用 MCP）

挂载 `mcp_config.json` 后可直接使用以下 MCP 工具（或在终端调用 `cloud_boot.py`）：

- `memory_recall(query, top_k=8, include_evidence=False)` — 四路混合检索（FTS5 + 语义向量 + 1-Hop 图谱 + RRF）。
- `memory_read_conversation(event_id, before=2, after=2)` 可从 `memory_recall` 的 `events` 命中向前后读完整问答。沿用检索时的 `time_range`。用 `next_event_id` 继续向后读时设 `before=0`。相邻摘录仅作线索。
- `memory_review_conversation(event_id)` 会调用模型，仅在用户明确需要回顾整场会话时使用。若返回 `processing`，按 `poll_after_seconds` 提示用原参数重试。结果不写入记忆库。
- `memory_get_evidence(ids)` — 精确调阅不可变 Layer 0 原话（`mem_*`）。
- `memory_add_note(section, content, title, tags, slug)` — 写入常青备忘（`pinned_contract` / `manual_memo` / `preference`）或 `/notes` 文档（`note_doc`）。
- `memory_record_experience(summary, topic, entities, visibility)` — 记入跨端里程碑与发现。
- `memory_list_recent(limit=20, source_filter=None)` — 浏览全端近期互动。
- `memory_amend_event(event_id, content, kind="note")` — 对不可变原话附加非破坏性批注。

## 3. 无 Hook 场景批量记账 (`record-batch`)

若所在云端环境不触发 `Stop` Hook，可在阶段性收尾或每 3～5 轮一次性幂等推送：

```bash
python3 .agents/plugins/hakimi-cloud-memory/scripts/cloud_boot.py record-batch --json-file - <<'EOF'
[
  {"user": "<用户原话>", "assistant": "<哈基米回复>", "timestamp": "<ISO时间>", "source": "[\"antigravity\",\"<ConversationID>\",\"turn:1\"]"}
]
EOF
```

原始对话向量化、会话上下文关联与双时态语义事实抽取均由 DX4600 服务端后台异步完成（不再自动生成情景归档摘要，仅按需使用 `memory_review_conversation` 总结整场会话），云端沙盒无需执行归档或同步 Google Drive。
