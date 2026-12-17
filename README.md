# Hakimi Memory (`hakimi-memory`)

Hakimi Memory 是运行在 DX4600 上的记忆服务。Antigravity（AGY，Mac 与 Cloud）、Hakimi Surf 和 Hermes 通过它保存和检索记忆，Inspector 把原话、事实和实体之间的关系显示在星图上。

**接手项目先读[当前交接记录](docs/HANDOFF.md)**，了解上次核查的代码版本、线上状态、验证范围和下一步。查接口看 [API 约定](docs/API_CONTRACT.md)，查 AGY 入库和对话链看 [AGY 维护指南](docs/AGY_CONTEXT.md)。

## Codex 与 Antigravity 中的 Gemini 如何协作

**Codex** 和 **Antigravity（AGY）中的 Gemini** 共同开发这个仓库。双方都可以实现功能或复核对方的改动，具体分工以用户本轮要求为准。文档中的 Hermes 是记忆系统运行时的 Agent 和模型调用入口。下文的「AGY 原话」指记忆库收录的对话，开发进度以 Git 和交接记录为准。

1. **核对工作区**。两边都运行下列命令。共用同一目录时，先读对方尚未提交的改动，包括新文件。使用独立副本时，通过可访问的提交或补丁同步，并单独核对未跟踪文件。MCP 不会同步 Git 变更。
2. **按文件分工**。一个模型实现，另一个复现问题、检查边界并验证结果。并行改代码时，共用文件由一方整合。发现同一段已有新改动，先读差异再合并，保留已有工作。
3. 用[交接模板](docs/HANDOFF.md#交接模板)**留下证据**。区分本地测试、隔离测试和生产验证。只记录必要的汇总，不贴私聊、令牌、密钥或完整日志。

同一工作区内，Codex 和 Antigravity 使用 [`temp-workspace`](clients/workspace_bus/README.md) 显式发送精简卡片，按路径领取租约。双方都不自动同步聊天原文。

- 开工先用 `temp-workspace brief` 查看近期卡片和活跃租约。修改前用 `claim` 认领涉及的路径，妥善保存返回的租约 ID 和令牌。遇到冲突先协调分工。
- 交接时用 `post` 发一张短卡，写清结论、文件和验证结果。长任务按需 `renew`，收工用 `release` 释放自己的租约。令牌不写入卡片。
- 只将值得长期保留的决策、架构约定和踩坑经验按需同步到 DX4600。先用 `promote --dry-run` 核对候选，再按类型 `promote`。后续用 `pull --query` 检索。

需要子代理独立核对资料时，优先用本机 [`$agy-subagent`](skills/agy-subagent/SKILL.md)。主代理先选取允许共享的最少材料，收到结果后自行复核证据。此技能与记忆服务的后台生成分别运行。

```bash
git rev-parse --show-toplevel
git status --short --branch
git log -3 --oneline
git diff --stat
git diff --cached --stat
```

**Codex 交给 Antigravity 中的 Gemini**

> Gemini，请先读 README.md 和 docs/HANDOFF.md，核对当前工作区、基线提交和 Codex 留下的改动。本轮请负责「任务和文件范围」。保留范围外的改动，完成后在交接页写明修改、验证结果和留给 Codex 的事项。

**Antigravity 中的 Gemini 交给 Codex**

> Codex，请先读 README.md 和 docs/HANDOFF.md，确认能看到 Gemini 的最新改动。本轮请负责「任务和文件范围」。先核对实际差异和已有测试，保留范围外的改动，完成后在交接页写明修改、验证结果和留给 Gemini 的事项。

## 按任务找代码

| 要查什么 | 从这里开始 | 重点验证 |
| --- | --- | --- |
| AGY 对话有没有入库 | [Mac 客户端](clients/mac_cli/README.md) · [Cloud 客户端](clients/antigravity_cloud/README.md) · [原话存储](src/hakimi_memory/storage/owner_events.py) | 逐字稿 SHA-256、时间、去重和离线重放 |
| 长回复和“继续吧”能否找回 | [全文切分](src/hakimi_memory/passages.py) · [上下文](src/hakimi_memory/agy_context.py) · [索引](src/hakimi_memory/storage/agy_index.py) · [检索](src/hakimi_memory/retrieval.py) | 同来源、同会话、步骤顺序和时间过滤 |
| 如何从原话顺着会话读 | [识别会话与相邻轮次](src/hakimi_memory/storage/conversations.py) · [星图阅读器](src/hakimi_memory/inspector_ui/conversations.js) · [核对旧备份](docs/AGY_CONTEXT.md#从旧版-agy-备份补回会话位置) | 同一问题的多次回复可在一轮内切换。分支冲突、独立备份片段和筛选缺口会断开 |
| 如何回顾长会话 | [原话窗口](src/hakimi_memory/storage/conversations.py) · [分段与回顾](src/hakimi_memory/pipeline/review.py) · [停用情景归档](docs/RAW_HISTORY.md#停用情景归档) | 以任意一轮为锚点，按需总结整场会话。回顾不写入记忆库 |
| 新原话怎样变成事实 | [任务调度](src/hakimi_memory/pipeline/workers.py) · [原话分段](src/hakimi_memory/pipeline/raw_dialogue.py) · [批次提交](src/hakimi_memory/storage/archive_plan.py) | 每条事实要引用当前片段。提交前复核会话顺序，失败时整批保留待处理 |
| 为什么实体或连线缺失 | [批次处理](src/hakimi_memory/pipeline/archiver.py) · [事实抽取](src/hakimi_memory/pipeline/fact_extractor.py) · [实体识别](src/hakimi_memory/entities.py) · [存储](src/hakimi_memory/storage/owner_knowledge.py) | 对照 `entity_origins` 的证据、`entities` 和 `fact_entities` |
| 历史对话重建后会怎样 | [从原话重建](docs/RAW_HISTORY.md) · [隔离回放](scripts/replay_raw_history.py) · [对照库](scripts/compare_raw_history.py) · [检索对照](scripts/benchmark_raw_history.py) · [旧摘要实验](docs/ENTITY_REBUILD.md) | 检查原话覆盖、归属、事实支持度、实体证据和星图。实验不写入正式库 |
| 星图为什么看不到某条记录 | [图数据](src/hakimi_memory/diagnostics.py) · [星图](src/hakimi_memory/inspector_ui/constellation.js) · [搜索和详情](src/hakimi_memory/inspector_ui/graph_hud.js) · [对话链](src/hakimi_memory/inspector_ui/dialogues.js) | 按层限量、可见图层和时间轴，刷新后保留位置，普通刷新能加载新资源 |
| 谁能读写哪些记忆 | [身份与权限](src/hakimi_memory/auth.py) · [REST](src/hakimi_memory/api/) · [MCP](src/hakimi_memory/api/mcp_server.py) | 不同身份的读取范围、跨区拒绝和 Inspector 独立认证 |

## 从原话到星图

原话是私有记忆的依据。检索和星图可以直接沿会话读取原话，事实与实体直接从原话抽取。需要回顾时临时总结整场会话。上线状态以[交接记录](docs/HANDOFF.md)为准。

**在星图里看原话**

打开「对话链 → 原话会话」，按预览、日期或来源筛选。点击某一轮看完整问答。长会话每页 16 轮，选「全链」查看整场连线。点原话节点也可以用「上一轮」「下一轮」浏览，或用「查看会话」回到它在会话中的位置。分段虚线从会话节点指向片段开头。前后关系未确认时，阅读器会标出断点。

「短句跟进」保留“继续吧”与先前任务的关联。会话连线直接由原话生成，旧归档入口默认隐藏。新旧原话的会话识别规则见[会话维护指南](docs/AGY_CONTEXT.md#按会话归档)。

**按话题浏览**

在搜索框下方选「话题」，或在 Inspector 地址后加 `/?layout=topics#/`。首次进入默认显示「星轨」，浏览器会记住之后的选择。悬停话题名可以看跨组引用，点名称或用下拉框展开。关闭节点详情后按 Esc 回到全部话题。两种布局分别保留手动固定的位置。

总图中每个节点只出现一次，展开某个话题时也能找到与它相关的共享节点。选中原话仍可沿真实对话链查看前后轮次、同轮的不同回复和跨组证据。群聊单列，缺少依据的内容放在「未归类」。分组只用当前窗口已有的私人向量与关联，不写回记忆，不额外调用模型。详见[分组规则与隔离试验](docs/TOPIC_MAP_TRIAL.md)。

**让模型查原话**

1. 调用 `memory_recall`，例如 `{"query":"当初为什么换到 Hermes","layers":["events"]}`。命中的原话会带前后各至多两轮摘录。省略 `layers` 可同时查事实、小本本和笔记。
2. 用 `memory_read_conversation` 传入命中轮次的 `event_id`，直接读取连续的完整原话。向后翻时把 `next_event_id` 作为下一次的锚点，并设 `before=0`。需要核对离散证据时用 `memory_get_evidence`。按用户的时间范围查询时，后续读取也带上该范围。
3. 用户明确需要整场回顾时，用 `memory_review_conversation` 传入任意一轮的 `event_id`。返回 `processing` 时按 `poll_after_seconds` 提示使用相同参数继续查询。回顾会调用模型，结果不写入记忆库。

**写入和检索**

- 检索在内存中融合 SQLite FTS5、向量、实体和显式关系、时间与热度。AGY [全文分段](docs/AGY_PASSAGE_TRIAL.md)和短回复索引在 DX4600 已启用，配置项 `HAKIMI_AGY_INDEX_ENABLED` 在新安装时默认关闭。会话链无需重新生成向量。
- DX4600 的混合检索启用了 `HAKIMI_RECALL_EVENT_SLOTS=1`。请求至少 5 条结果并允许检索原话和其他层时，系统会尽量保留原话排名第一的匹配。原话已入选时沿用原位置，缺失时补在末尾。得分更高、仅靠图关系召回的事实受到保护。新安装默认关闭，可选 0、1、2。两种排名共用查询向量和过滤条件。参见[上线核验与历史补写](docs/RAW_HISTORY.md#正式上线与分批补写)。
- 后台默认满 40 轮活跃原话时保留最新 20 轮，按同一会话的连续片段处理较早的原话，每批最多 20 轮。先遮蔽已配置的密钥和已知凭据模式，再把问答分段交给私有区模型。抽取出的事实逐条引用原话，实体在本地按引用核实。处理后的原话标记为 `archived`，即使没有摘要也始终可检索。
- DX4600 与新安装均使用 `HAKIMI_CONVERSATION_SUMMARY_TURNS=0`。后台和手动处理都只抽取事实，检索和星图不再载入情景归档。原有安装更改配置后仍保留旧数据。若需迁移，先阅读[证据校验和撤回步骤](docs/RAW_HISTORY.md#停用情景归档)。

**星图默认不限数量。** 在「图层 → 星图规模」选择「不限」，一次载入事实、原话、原话会话、小本本、笔记和独立会话的全部可用节点。实体来自已载入的事实关联，文本片段不单独画点。星图沿用 Inspector 权限，群聊会话只显示概要。节点再多也不会替缺失的事实自动生成实体。

- 「按层设置」接受正整数，留空的图层全部载入。「恢复默认」会清空数量并包含已过时事实。旧版保存的数量不再生效，已选的可见图层和时间轴仍影响可见数量。排查缺失时，切回「全景」和「LIVE」，再核对[接口](docs/API_CONTRACT.md#9-inspector-dialogue-paths-port-12151)的 `truncated`。
- 原话节点先显示预览，点开时再读取完整对话。「原话会话」遵守原话节点的手动限量。需要完整路径时选择「不限」。「短句跟进」中的实线表示有步骤记录的跟进，虚线表示同会话的前次存档，中间可能缺少对话。

### Zone 2 实体与历史补关联

- 私有 REST 事实和 MCP 经历优先保留调用方的名称，再从标题和正文补充明确出现的已知名称，每条最多 16 个。公开经历和群聊不使用这套规则。可通过 `HAKIMI_OWNER_ENTITY_ALIASES` 增加明确的别名，例如 `{"Orchid Lab":["OrchidLab"]}`。不会批量改名或合并已有节点。
- 查看 `GET /v1/facts/{fact_id}` 的 `entity_origins`。自动关联会标注来源和支持它的原话 ID。直接写入的正文提及可以没有原话 ID。历史标签或客户端提供的标签可能没有来源字段。
- 例如 AGY 用户原话为“我喜欢乌龙茶”，对应事实为“用户喜欢乌龙茶”，本地规则才会根据匹配的自述补上 BOISER。只看用户字段，不使用逐字稿自动附加的说话人前缀。引语、助手建议和简短确认不能单独确定身份。

[历史补关联工具](src/hakimi_memory/entity_backfill.py)只处理已有且当前有效的事实。下面的命令默认只读，使用当前配置的数据目录与密钥，不会调用模型。

```bash
uv run --frozen python -m hakimi_memory.entity_backfill --dry-run --category turn_recap --entity BOISER
```

需要写入时，先核对范围和可恢复的备份。保持相同筛选条件，将 `--dry-run` 换成 `--apply`，同时传入预演的 `--expect-links <additional_links>` 和 `--expect-plan <plan_sha256>`。数量或候选记录变化时整个事务回滚。工具只追加加密标签、来源和实体索引，更新检索游标。重复执行不会增加热度。没有事实的历史归档需要另行处理。

## 权限与运行边界

DX4600 私人区先用 Hermes，失败时[按需唤醒 Mac 上的 AGY CLI](clients/agy_cli/README.md)。Mac 离线时后台抽取保留原话等重试。群聊使用隔离 Hermes，备用仍为 Vertex。向量计算继续使用 `gemini-embedding-001`。新安装默认沿用原来的 Vertex 备用，须单独配置 Mac 配对。

| 权限区 | 相对数据目录的 SQLite 文件 | 数据和访问范围 |
| --- | --- | --- |
| Zone 2 | `owner.sqlite3` | 原话与追加修订（Layer 0）、小本本和笔记（Layer 1）、双时态事实（Layer 2）、实体关联和私人账本。各 `owner` 客户端共享私有区 |
| Zone 1 | `sessions/<sha256(scope)>.sqlite3` | 每个会话独立保存历史切片、成员资料和纪事，按令牌允许的 scope 访问 |
| Zone 0 | `world.sqlite3` | 公共事件、互动、分享与账本 |

敏感载荷通过 [Vault](src/hakimi_memory/vault.py) 加密，全文检索索引在内存中构建。原话只能追加，纠错使用修订记录。来源筛选不提供权限隔离。主 Agent 使用 `owner` 权限访问 `/mcp` 的 [9 个工具](docs/API_CONTRACT.md#exposed-mcp-tools)。会话回顾、事实提取和群聊压缩使用独立的 `memory-isolated` 配置，关闭工具、MCP、个人记忆和用户画像。模型请求可能发送到配置的云端服务。

- **12150** 提供 REST `/v1/*` 和 MCP `/mcp`。MCP 仅允许 `owner` 和 `admin`。用 `GET /v1/auth/whoami` 确认当前身份，`GET /v1/status` 按权限返回状态。
- **12151** 提供 Inspector 的星图、体检、检索调试、记忆浏览与评测。使用 `HAKIMI_INSPECTOR_TOKEN`，未配置时回退到 `HAKIMI_TOKEN_ADMIN`，两者都缺失时受保护接口返回 503。登录使用签名的 HttpOnly、SameSite=Strict 会话 Cookie。DX4600 的 [Compose 配置](compose.yaml) 仅绑定 IPv4，Inspector 限局域网或 Tailscale 访问，避免公网转发和 IPv6 通配绑定。

## 本地开发与验证

使用 Python 3.12 和 uv。在仓库根目录运行下列命令。客户端测试需要显式包含 `clients/tests`。

```bash
uv sync --locked --python 3.12
uv run --frozen ruff check .
uv run --frozen ruff format --check .
uv run --frozen pytest -q tests clients/tests
git diff --check
```

修改星图时再用 Node.js 检查模块语法，并在浏览器里验证选中、时间回溯和刷新。检索基准使用独立临时库，可加 `--json` 输出完整结果。

```bash
for file in src/hakimi_memory/inspector_ui/*.js; do node --check "$file" || exit 1; done
node --test tests/*.test.mjs
uv run --frozen python -m hakimi_memory.eval_benchmark
```

### 本地启动

参照 [.env.example](.env.example) 在本地分别设置测试库的 Fernet 密钥 `HAKIMI_MEMORY_ENCRYPTION_KEY`、控制台令牌 `HAKIMI_INSPECTOR_TOKEN` 和所需客户端令牌。使用新的测试目录，已有数据库需要匹配原密钥。以下两种启动方式选一种。

```bash
# 单独运行 Inspector，默认不启动事实抽取和导出任务
uv run --frozen hakimi-memory-inspector --data-dir ./data/dev --host 127.0.0.1 --port 12151

# 同时启动 API 和 Inspector，共享服务实例，关闭后台任务
HAKIMI_MEMORY_DATA_DIR=./data/dev HAKIMI_MEMORY_HOST=127.0.0.1 HAKIMI_MEMORY_PORT=12150 \
  HAKIMI_INSPECTOR_ENABLED=true HAKIMI_INSPECTOR_HOST=127.0.0.1 HAKIMI_INSPECTOR_PORT=12151 \
  HAKIMI_BACKGROUND_WORKERS_ENABLED=false uv run --frozen hakimi-memory
```

### 迁移、导出与备份

只在迁移任务中使用下面的预检。将示例目录换为实际来源，目标使用独立测试目录。迁移需要配置目标加密密钥，源库密钥不同时还要提供匹配的源密钥。

```bash
uv run --frozen hakimi-memory-migrate \
  --antigravity-dir ~/Documents/Antigravity \
  --surf-data-dir /path/to/surf/data \
  --target-data-dir ./data/migration-check \
  --dry-run
```

`--dry-run` 只检查来源。正式迁移后，切换前确认退出码为 0 且 `verification_gate.all_passed=true`。五项校验包含会话记录 ID、证据链和解密后的语义向量。缺少历史向量的记录可以通过，跳过会话或存在不可读的语义向量、公共互动、待分享记录会阻止通过。

[单向导出器](src/hakimi_memory/exporter.py) 可将可读 Markdown 写到 `Antigravity_Memory_Export/`，将加密 SQLite 备份写到 `Hakimi_Memory_Backup/`，保留 7 份日备和 4 份周备。旧目录 `Antigravity_Memory` 保持冻结。
