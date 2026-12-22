# Hakimi Memory 开发交接 · Codex 与 Antigravity 中的 Gemini

[返回项目首页](../README.md) · [接口与权限](API_CONTRACT.md) · [AGY 入库与索引](AGY_CONTEXT.md) · [Hermes 接入](../clients/hermes/README.md)

## 2026-12-22 11:18 DX4600 补齐 `memory_record_experience` 证据入参、校准主动经验体检豁免并补绑线上证据链（`experience-evidence-20261222-0702f61d`）

**发布**　在 `c477a7b` 基线上合入提交 `0702f61`（`0702f61d0fcfb944fdbb8183b74040712047bc13`，5 文件）：`src/hakimi_memory/api/mcp_server.py` 为 `memory_record_experience` 新增可选 `evidence_event_ids` 入参（去重、限 64 条、非列表报错，仅用于 `visibility="owner_private"` 不泄露至 Zone 0）；`src/hakimi_memory/diagnostics.py` 新增 `_is_explicit_experience_fact()`，在 `_check_orphan_evidence` 中仅对非 `episode:`/`events:` 来源的主动写入 `category="experience"` 豁免空证据扣分（新增 `exempt_experience_facts_without_evidence` 指标，保留断链严查与重复/矛盾检测参与）；同步更新 `docs/API_CONTRACT.md` 与 2 组回归测试。线上数据侧对 `om_eea37b73e70848299878`（`hakimi-finance 财务系统上线`）先做 SQLite 在线热备，再经 `OwnerStore._fact_transaction(None)` 原子补绑两条 Layer 0 原话证据（`mem_ae367b4ff3502dd0da2162c47999c1b9`、`mem_90878e69d877e738289474286a21a506`）。

**验证**　本地内存盘全量回归通过：`ruff check/format --check`（146 文件洁净）、`pytest -q` **581 passed, 0 failed**。DX4600 离线只读 UID `10001` 冒烟与包内 `RECORD` 校验通过（`106` 条全量 / `97` 条包内文件），容器 `(healthy)`（`RestartCount=0`），`127.0.0.1` 与 `192.168.50.116` 双端口 `12150/12151` `healthz` 与 `hakimi-bot` `12141/healthz` 均 `200`，未登录 `/api/graph/constellation?tier=galaxy` 严格 `401`。本地 Git、NAS `/app/src`、容器 `/app/src` 与 `site-packages` 全部 **97 个**运行文件四端 SHA-256 一致（聚合指纹 `a463d8c47a83`）。补绑后线上全景体检恢复 **`100 / 100 healthy`**（`8/8 ok`，`orphan_evidence` `count=0`、`penalty=0`、`exempt_log_recap=49`、`exempt_experience=0`）。

**运维**　轻量 Overlay 仅更新 2 个 Python 运行文件并同步 `docs/API_CONTRACT.md`，镜像 `hakimi-memory:experience-evidence-20261222-0702f61d`（`sha256:c1bde7387e73`），仅重建 `hakimi-memory`，未改动配置、密钥与其余容器。回退脚本：`/volume2/docker/hakimi/memory/rollbacks/experience-evidence-20261222-0702f61d/rollback.sh`（恢复旧镜像 `094d35dad8d8`，保留实时数据）；补绑前 `owner.sqlite3` 热备：同目录 `owner.sqlite3.bak`（`0600`，`123 MiB`，SHA-256 `1ec80f9f2a26...`）。

## 2026-12-22 10:53 DX4600 桌面星海按需显示连线与黑洞名（`quiet-sky-20261222-cfa56e06`）

**发布**　`cfa56e0` 在 3D 的语义、时空和层级三种视图中默认隐藏节点关系线，同时移除隐藏线的点击区域。悬停、选中、搜索和体检仍可查看相关连线。2D、3D 只在悬停或选中黑洞时显示对应的 `BOISER` 或 `Hakimi`。实体原名和搜索匹配保持不变。2D 单独保存黑洞半径，隐藏名称时仍能点击黑洞，连线端点继续跟随绕转。

**验证**　Ruff、198 项 JS 和 580 项 Python 测试通过。Edge 在正式站从旧版普通刷新，34 个 JS 模块均加载新版。3D 三种视图静置时节点关系线及其点击区域均为 0。已验证两种维度的悬停、选中、移开和取消选择，以及切换视图、暂停与恢复。3D 静置 5.3 秒，双黑洞更新 159 帧，主星图没有重画或重传缓冲区。

**运维**　发布 4 个 UI 脚本，镜像 `094d35dad8d8`，资源版本 `7795eb30013747f1`。Git、NAS 源码、容器源码与安装包的 97 个运行文件及 RECORD 均通过校验。36 个 HTTP 资源匹配，双端口健康检查 200，未登录星图 401，登录后三档星图均 200。仅重建 `hakimi-memory`。在 DX4600 执行 `/volume2/docker/hakimi/memory/rollbacks/quiet-sky-20261222-cfa56e06/rollback.sh` 可恢复上一版脚本和镜像 `3873be958fab`，保留实时数据。

## 2026-12-21 23:07 DX4600 桌面 3D 双黑洞持续绕转（`binary-orbit-20261221-33989656`）

**发布**　`3398965` 让双黑洞以 2D 的角速度持续绕转，约 131 秒一圈。星图静置后，独立 WebGL 画布只绘制吸积盘和黑洞，再与光带、名称合成到中央画布。点击区域、选中弧线和搜索连线跟随实时位置。前后重叠时仍会继续运行，重复点击「3D 星海」也不会隐藏画布。暂停、后台和减少动态效果会停止动画。浏览器回收独立 WebGL 上下文时改用主画布。

**验证**　Ruff、196 项 JS 和 580 项 Python 测试通过。Chrome 本地以正式数据静置一整圈，中央画布更新 3,929 帧，主星图重画 0 次。Edge 正式页从旧版刷新后加载新版 34 个 JS 模块，静置 6.9 秒更新 207 帧，主星图没有重画或重传缓冲区。已复测点击选中、暂停恢复、重复点击 3D 和 2D → 3D 切换。

**运维**　发布 4 个 UI 脚本，镜像 `3873be958fab`，资源版本 `8d89f32538ad8f41`。Git、NAS 源码、容器源码与安装包的 97 个运行文件及 RECORD 均通过校验。正式 HTTP 资源 36/36 匹配，双端口健康检查 200，未登录星图 401，登录后三档星图均 200。仅重建 `hakimi-memory`，配置与挂载不变。回退命令为 DX4600 上的 `/volume2/docker/hakimi/memory/rollbacks/binary-orbit-20261221-33989656/rollback.sh`，恢复旧脚本和镜像 `effc594384b6`，保留实时数据。

## 2026-12-21 22:32 DX4600 桌面 3D 星海沿用原版 2D 星点（`sky-atlas-20261221-96738e37`）

**发布**　`96738e3` 以原版 2D 的 Canvas 星点为准。WebGL 缓存同一份星点和标记，保留会话虚线圈、置顶小本本斜线、图像文献紫色光环及公开切面。两种视图共用侧栏、图例与内外排。3D 双黑洞靠近后有交织和前后遮挡，选中时沿淡弧线显示关联，实体光晕随关联事实数增长并封顶。

**验证**　原版与新版 2D 的 13 种星点 × 5 档星等 × 2 种主题 × 3 种状态共 390 组位图逐像素一致。Ruff、580 项 Python 和 194 项 JS 测试通过。3500 节点布局计时曾在并发测试中超时，单跑、串行和默认并发复测均通过。Edge 正式页实测 3D → 2D → 3D，图例、内排和节点计数一致。

**运维**　只发布 12 个 UI 文件。镜像 `effc594384b6`，资源版本 `e6c95ce24eb759e7`。Git、NAS 源码、容器源码、安装包的 97 个运行文件及包内 RECORD 校验通过。正式 HTTP 资源 36/36 匹配，双端口健康检查 200，未登录星图 401，登录后 core、galaxy、full 均 200。只重建了 `hakimi-memory`，配置和数据挂载不变。需回退时在 DX4600 执行 `/volume2/docker/hakimi/memory/rollbacks/sky-atlas-20261221-96738e37/rollback.sh`，校验版本后恢复旧源码与镜像 `66bbc14480cc`，保留实时数据。

## 2026-12-21 19:55 DX4600 上线零依赖 WebGL2 3D 星图（3 种 Z 轴模式）与统一左侧边栏（`constellation-3d-20261221-d59d47f`）

**发布**　在 `396a2bd` 基线上合入提交 `d59d47f`（`d59d47f806f6cfec4f8806ea76dde6fa6fcf4d8c`，14 文件：后端 `topic_layout.py` / `diagnostics.py` / `scripts/preview_galaxy_constellation.py` 向后兼容增补第 3 语义 SVD 轴 `topic_map.topic_z` 与 `topic_map.node_z`，保持 `topic_coords` 严格二维对且 `tier="galaxy"` 零 `event:*` 泄露；前端新增零依赖 WebGL2 3D 渲染与数学模块 `constellation_3d.js`、`constellation_3d_math.js`，并更新 `index.html`、`styles.css`、`studio.css`、`app.js`、`graph_hud.js`、`constellation.js`，提供 2D/3D 视图切换、3 种 Z 轴模式（语义/时间/层级）及统一左侧边栏 HUD，附 3 组新增回归测试）。通过轻量 Overlay 构建镜像 `hakimi-memory:constellation-3d-20261221-d59d47f`（`sha256:66bbc14480cc`），仅更新 10 个运行文件（含 2 个新增 JS 文件，已追加/更新 `dist-info/RECORD`）并同步 `scripts/preview_galaxy_constellation.py` 至 NAS `app/scripts/`，平滑重建 `hakimi-memory` 容器，未触碰 `.env`、`compose.yaml`、`/run/secrets`、在线数据与其余容器。

**验证**　本地全量回归与浏览器验收全绿：`ruff`（146/146 文件）洁净、Python `pytest` **580 passed**、JS `node --test` **175 passed**、Chromium WebGL2 实时渲染 QA 零控制台与网络错误。DX4600 离线只读 UID `10001` 冒烟（`SMOKE_OK`，合成向量 `topic_z`/`node_z` 及 `103` 条全量 / `94` 条包内 `RECORD` 校验通过），容器 `(healthy)`（`RestartCount=0`）；`127.0.0.1` 与 `192.168.50.116` 双端口 `12150/12151` `healthz` 均 `200`（`hakimi-bot` `12141/healthz` 保持 `200`），未鉴权 `/api/graph/constellation?tier=galaxy` 严格 `401`；静态资源版本 `b19ccf4d1dc39d23` 下 `/` 壳页（含 `constellation-3d-canvas`、`hud-dock`、`view-mode-3d`、`z-mode-tools`）、`/static/constellation_3d.js`、`constellation_3d_math.js` 及全部更新 JS/CSS 均返回 `200` 且保持严格零外链 CSP；`src/hakimi_memory/` 全部 **94 个**运行文件四端 SHA-256 一致（聚合指纹 `833b95288008`）。容器内只读实库 `tier=galaxy&include_topics=true` 核验：`1,871` 节点 / `3,705` 边（含 `3,861` 延迟原话，总计 `5,732` 节点），热命中 **`6.88–7.05 ms`**（`1,558,664 B` gzip，ETag `304` 生效），`topic_map.topic_z` `14` 项全部位于 `[-0.8609, 0.92]`，`topic_map.node_z` `797` 项位于 `[-0.911, 0.9488]` 且 **`0` 条 `event:*` 泄露**，`topic_coords` 保持严格 2 元对。

**回退**　`/volume2/docker/hakimi/memory/rollbacks/constellation-3d-20261221-d59d47f/rollback.sh`（旧镜像 `hakimi-memory:before-constellation-3d-20261221-d59d47f`，`sha256:0123469a25b9`，`0700` 完整备份含 `before/`、`new/`、`manifest.json` 中对 2 个新增 JS 标记 `"existed": false` 回退自动清理，保留实时数据库）。

## 2026-12-21 19:04 DX4600 上线重复事实「两条都保留」持久化忽略与 `owner/repo` 切面防护（`dup-keep-both-20261221-3fcb332`）

**发布**　在 `06667d3` 基线上合入提交 `3fcb332`（`3fcb3328aa67364b92ac27dcc9f09fa4302b0184`，12 文件：后端新增 `duplicate_dismissals` 持久化表、`dismiss_duplicate_pair` / `undismiss_duplicate_pair` / `list_dismissed_duplicates` 诊断接口、`_extract_repo_slugs` 不同 `owner/repo` 仓库切面误报防护及 `/api/checkup/{dismiss-duplicate,undismiss-duplicate,dismissed-duplicates}` 路由；前端在总览体检面板与星图 HUD 重复卡片提供「两条都保留（Keep Both）」与「已忽略重复对」恢复列表，同步更新 `docs/API_CONTRACT.md` 与 3 组回归测试）。通过轻量 Overlay 构建镜像 `hakimi-memory:dup-keep-both-20261221-3fcb332`（`sha256:0123469a25b9`），仅更新 8 个运行文件及 dist-info `RECORD`（同步 `docs/API_CONTRACT.md` 至 NAS `app/docs/`）并平滑重建 `hakimi-memory` 容器，未触碰 `.env`、`compose.yaml`、`/run/secrets`、在线数据与其余容器。

**验证**　本地全量回归全绿：`ruff` 洁净、Python `pytest` **575 passed**、JS `node --test` **155 passed**。DX4600 离线只读 UID `10001` 冒烟（`SMOKE_OK`，`101` 条全量 / `92` 条包内 `RECORD` 校验通过），容器 `(healthy)`（0 重启）；`127.0.0.1` 与 `192.168.50.116` 双端口 `12150/12151` `healthz` 均 `200`（`hakimi-bot` `12141/healthz` 保持 `200`），未鉴权 `/api/checkup/dismissed-duplicates` 与 `/api/graph/constellation?tier=galaxy` 严格 `401`；静态资源版本 `dd6ac5ab3fcbde4f` 下 5 个更新 JS/CSS 均返回 `200` 且包含 `btn-keep-both` / `dismiss-duplicate` 新符号；`src/hakimi_memory/` 全部 **92 个**运行文件四端 SHA-256 一致（聚合指纹 `42f5612a5f98`）。只读实库体检确认 `duplicate_dismissals` 表与索引已就绪且保持 `0` 行未改动，`FireOpalus/TRPG-editor` 与 `FireOpalus/lore-chronicle` 不再误报重复；当前体检 **`93 / 100 warn`**（`6/8 ok`，`contradiction_candidates=0`，`storage_security=ok`），保留其余 **2 对**真实待审重复项（`om_0c898d15cdc84b66956c` ↔ `om_c94a592e58a74533ba17`、`om_ce61d06165f241739eff` ↔ `om_3362c699436c466598d5`）供后续人工体验「两条都保留」。

**回退**　`/volume2/docker/hakimi/memory/rollbacks/dup-keep-both-20261221-3fcb332/rollback.sh`（旧镜像 `hakimi-memory:before-dup-keep-both-20261221-3fcb332`，`sha256:cdf04ab4c208`，`0700` 完整备份含 `before/`、`new/`、`manifest.json`，保留实时数据库）。

## 2026-12-21 16:28 DX4600 上线双黑洞星图审查精修 + Zone 1 512 活跃容量硬顶 + 方案 A 漫游日记保真隔离（`binary-core-cap-20261221-ff4fd28`）

**发布**　在 `cdc2b9e` 基线上合入打包提交 `ff4fd28`（12 文件，含双黑洞独立动画及审查 7 项精修：`constellation_core.js`、`constellation.js`、`galaxy_layout.js`、`index.html`、`styles.css`、`scripts/benchmark_constellation.mjs`、`tests/constellation_core.test.mjs`、`tests/knowledge_ring.test.mjs`，以及跨仓同步的 Zone 1 512 活跃容量硬顶：`session_store.py`、`tests/test_session_store_capacity.py`、`tests/test_zone1_evolution_and_capacity.py`）。通过轻量 Overlay 构建镜像 `hakimi-memory:binary-core-cap-20261221-ff4fd28`（`sha256:cdf04ab4c208`），仅更新受影响运行文件及 dist-info `RECORD` 并平滑重建 `hakimi-memory` 容器，未触碰 `.env`、`compose.yaml`、`/run/secrets` 与其余容器。

**方案 A 数据隔离**　对 2026-12-20 混合漫游日记 Self 记录 `sf_9a5fff93f8804ff4af04`（`source='patrol_diary'`，`domain_scope='patrol_diary'`，`private_chat=0`）在线上先行 SQLite 备份（`/volume2/docker/hakimi/memory/rollbacks/plan-a-patrol-diary-20261221/self.sqlite3.bak`，SHA-256 `14f1ce0e64a5...`），经真实 Vault 以新 AAD（`self:fact:self_social:patrol_diary:sf_9a5fff93f8804ff4af04`）无损重封装，将 `visibility_tier` 从 `self_personal` 降级为 `self_social`（原文 `topic`/`text`/`raw_summary` SHA-256 零变动）。

**验证**　本地内存盘全量回归全绿：`ruff check/format --check`（144 文件）、JS `node --test tests/*.test.mjs` **145 passed**、Python `pytest -q` **570 passed**。DX4600 离线只读 UID `10001` 冒烟与 92 条 `RECORD` 校验通过，容器 `(healthy)`（0 重启）；`127.0.0.1` 与 `192.168.50.116` 双端口 `12150/12151` `healthz` 均 `200`，未鉴权星图严格 `401`，`hakimi-bot` `12141/healthz` 保持 `200`；`src/hakimi_memory/` 全部 **92 个**运行文件四端 SHA-256 一致（聚合指纹 `ef85ab6cefdc`）；实库星图 `tier=galaxy` `1,765` 节点、`tier=full` `5,569` 节点 / `7,581` 边（`104.7 ms`）。线上实时 HTTP `/v1/self/recall` 实测：`zone="self"` + `caller_domain="minecraft:server:main"`（含尝试 `include_all_domains=true`）返回 `sf_9a5fff93f8804ff4af04` 为 `false`，`zone="owner"` + `include_all_domains=true` 完整可读且 `visibility_tier="self_social"`。

**回退**　代码与镜像回退包：`/volume2/docker/hakimi/memory/rollbacks/binary-core-cap-20261221-ff4fd28/rollback.sh`（旧镜像 `hakimi-memory:before-binary-core-cap-20261221-ff4fd28`，`sha256:e22114078703`，保留实时数据库）；方案 A 操作前库备份：`/volume2/docker/hakimi/memory/rollbacks/plan-a-patrol-diary-20261221/self.sqlite3.bak`。

## 2026-12-20 21:09 DX4600 上线星图双黑洞独立动画（`binary-core-20261220-31ab7428`）

**发布**　从 `cdc2b9e` 上的工作区发布，7 个文件的清单见回退目录中的 `release.sha256`（清单摘要 `9820f1967786`）。镜像 `hakimi-memory:binary-core-20261220-31ab7428`（`sha256:e22114078703`）只更新 5 个界面文件及安装清单。其余两个文件为测试和基准脚本。仅重建 `hakimi-memory`，未改配置或迁移数据库。默认仍打开全览，临时近景和绘制计数未发布。

**动画**　星图稳定后，中央小画布以 30 帧每秒为目标绘制双黑洞、吸积盘和名字。激活的连线在特效层跟随，暂停、减少动态效果或切到后台时停止公转。全览演示使用 3,243 个模拟节点，在 1280×720 视口内动画层为 224×224，连续更新 211 帧期间底图重绘和空间索引重建均为 0 次。

**验证**　内存盘单并发定向测试 25 项通过。隔离容器和线上 92 个运行文件、安装清单均通过校验。双端口及公网健康检查通过。未鉴权请求返回 401，鉴权后三档星图可读。切换前后完整图接口均返回 5,434 个节点和 7,316 条连线。浏览器加载静态版本 `31ab742822984ef7`，Edge 已登录星图页实测持续公转，刷新前后均显示 5,316 个可见节点。

**回退**　`/volume2/docker/hakimi/memory/rollbacks/binary-core-20261220-31ab7428/rollback.sh` 校验配置、镜像和文件后恢复上一版代码和镜像（`sha256:d31dfc2aabc1`），保留实时数据库。

## 2026-12-20 20:12 DX4600 上线星图增量布局和整图平移（`constellation-10k-20261220`）

**发布**　`81058fe` 基于 `bc6dcd6`，布局预热跳过固定节点之间的计算，平移缩放时复用可见节点列表、标签度量和静止子星团范围。从星点、标签或空白处拖动都会平移视图，开始平移时收起悬停卡片。保留单击查看、双击固定和滚轮缩放。镜像 `hakimi-memory:constellation-10k-20261220-81058fe`（`sha256:d31dfc2aabc1`）只更新 6 个前端文件及安装清单。仅重建 `hakimi-memory`，配置和数据库结构均未变动。

**验证**　内存盘单并发定向测试 18 项通过。万节点模拟图中实测从星点拖动，平移后可再次悬停和单击同一节点。复测时给 `scripts/preview_galaxy_constellation.py --mode demo --density 10k` 指定空的 `--data-dir`，运行 `node scripts/benchmark_constellation.mjs bc6dcd6 18152 120 2 --large`。线上浏览器加载静态版本 `d09497df2b49cc88`，91 个运行文件的 Git、NAS、容器源码和安装包哈希一致，安装清单校验通过。双端口和公网健康检查通过，未鉴权返回 401，鉴权后三档星图可读。切换前后完整图从 5,429 个节点、7,294 条连线增至 5,434 个节点、7,316 条连线，与同期新增的 3 条事实、2 个实体、19 条实体关联和 3 条证据关联相符。

**回退**　`/volume2/docker/hakimi/memory/rollbacks/constellation-10k-20261220-81058fe/rollback.sh` 核对配置、镜像和文件后恢复上一版代码和镜像（`sha256:f17d1683929c`），保留实时数据。

## 2026-12-20 19:09 DX4600 上线星图渲染优化（`constellation-perf-20261220`）

**发布**　`19f7217` 在 `8e8c9dc` 上加入按端点索引的绘制列表、双核心实时拾取、特效层局部清除与合成、悬浮提示缓存。保留画布分辨率和原有动画调度。镜像 `hakimi-memory:constellation-perf-20261220-19f7217`（`sha256:f17d1683929c`）基于线上镜像构建，只更新三个前端模块及安装清单。仅重建 `hakimi-memory`，未改动配置或迁移数据库。

**验证**　Node 123 项、Python 566 项通过。`scripts/benchmark_constellation.mjs` 可对照基线 `8e8c9dc` 复测。本地 Chrome 模拟库四轮回放每版 2,880 帧，均无超过 25 ms 的帧间隔，31 个画面检查点一致。线上静态版本 `8f4170a5439ff32b` 已在浏览器确认。91 个运行文件的 Git、NAS、容器源码及安装包哈希一致，安装清单校验通过。两端口健康，未鉴权 401，鉴权后三档星图可读，完整图发布前后均为 5,387 个节点、7,217 条连线。

**回退**　`/volume2/docker/hakimi/memory/rollbacks/constellation-perf-20261220-19f7217/rollback.sh` 校验配置、现行镜像与文件后恢复上一版代码及镜像（`sha256:6cce43da725d`），保留实时数据。

## 2026-12-20 17:54 DX4600 上线星图渐进加载动效防卡死修复（`anim-freeze-20261220`）

**发布范围**　在 `db20940`（`self-homing-zonek-20261220` 基线）上合入修复提交 `0f97621`（`0f976213146b0f74ff2a704b55e9a2e06bc89ca4`，5 文件：`galaxy_layout.js`、`galaxy_worker_client.js`、`constellation.js`、`graph_hud.js`、`tests/galaxy_perf_engine.test.mjs`），仅通过轻量 Overlay 平滑重建 DX4600 `hakimi-memory` 容器（镜像 `hakimi-memory:anim-freeze-20261220-0f97621`，`sha256:6cce43da725d...`），未触碰 `.env`、`compose.yaml`、`/run/secrets`、在线 SQLite 数据卷与其余容器：
- **消除渐进加载未固定星点冻死（`galaxy_layout.js`、`galaxy_worker_client.js`、`constellation.js`）**：新增 `shouldPreserveUnpinnedGalaxyPos()`，在 `core -> galaxy`、`galaxy -> full` 与 `refresh` 时严格保留手动 Pin 节点与锚点未偏移星点，不再用过期坐标覆写或临时钉死已偏移星云内的未固定星点，并在检测到锚点偏移时自动抬升预热步数与初始 `alpha` 一次性收敛至精确稳态（DX4600 实库回放：`core -> galaxy` 偏离 >200px 节点 `683 -> 0`、最大偏差 `3,207px -> 97px`；`galaxy -> full` 偏离 >200px 节点 `823 -> 0`、最大偏差 `4,938px -> 106px`）。
- **确定性全量滑行、最后帧必绘与直出 `tier=galaxy`（`constellation.js`、`graph_hud.js`）**：新增 `_evalPrevVisualState()` 与 `flight` 中途交接，为所有偏移未固定星点（含 `moons`/`refresh`/入场中途/话题 `flight` 中途）挂载确定性 `420ms` 平滑滑行并在完结帧刷新空间索引与标签缓存；`_tick()` 在任意物理或相机步进帧后强制 `_forceBaseRedraw = true` 防止最后 1 帧被双画布缓存跳过；稳态 Galaxy 模式下 `setVisibleKinds` / `setOnlyIssues` 改为直接重绘不再无谓 `reheat`；首屏默认加载直出 `tier=galaxy`，消除冗余 `core -> galaxy` 双次拉取打断首屏入场动效。

**线上实测与验证**　本地 RAM-disk 回归全绿：`ruff check/format --check` 全过、JS `node --test tests/*.test.mjs` **115 passed, 0 failed**（含 4 项新增动效回归测试）、Python Inspector/Progressive 定向回归 **30 passed**。DX4600 离线只读 UID `10001` 冒烟通过，容器 `(healthy)`（12s），`127.0.0.1` 与 `100.64.0.1` 双端口 `12150`/`12151` `healthz` 均 `200`，未鉴权 `/api/graph/constellation?tier=galaxy` 严格 `401`，4 个更新静态 JS 均返回 `200` 且新符号生效，热命中 `tier=galaxy` **`7.2 ms`**（`1,352,851 B` gzip）；`src/hakimi_memory/` 全部 **90 个**运行文件四端 SHA-256 100% 一致（聚合指纹 `c92df5b50d76`）。回退包：`/volume2/docker/hakimi/memory/rollbacks/anim-freeze-20261220-0f97621/`（`old.id` `f5fa1548524d`、`new.id` `6cce43da725d`、`rollback.sh`，旧镜像 `hakimi-memory:before-anim-freeze-20261220-0f97621`）。

## 2026-12-20 17:01 DX4600 上线 Self 混合归巢（去硬分桶全语义主题分簇）与 Zone K 知识库跨模态记忆关联（`self-homing-zonek-20261220`）

**发布范围**　在 `f98d8ea`（`constellation-stats-20261220` 基线）上合入主提交 `91d3433`（`91d34330a05b1b6b00c1262b37ecc966efffff3a`，21 文件；并已清理 DX4600 `:18155` 临时预览容器与 `/tmp/hakimi_preview_18155`），仅通过轻量 Overlay 平滑重建 DX4600 `hakimi-memory` 容器（镜像 `hakimi-memory:self-homing-zonek-20261220-91d3433`，`sha256:f5fa1548524d...`），未触碰 `.env`、`compose.yaml`、`compose.tailscale.yaml`、`/run/secrets`、在线 SQLite 数据卷、其余容器与 `topic_layout.py` Zone 2 聚类内核：
- **Self 自身记忆方案 A 混合归巢与去硬分桶全语义子簇（`self_store.py`、`diagnostics.py`、`galaxy_layout.js`、`galaxy_worker_client.js`、`topic_map.js`、`constellation.js`、`graph_hud.js`）**：新增只读 `SelfStore.load_graph_facts()`（解除 200 条上限并解密单位 `768d` 语义向量）；在 `build_constellation_graph()` 中复用 Zone 2 话题质心与 2D 基底对每条 `self_fact` 做零污染只读投影（`lineage` → 语义余弦 `self_personal >= 0.22` / `self_social >= 0.34` → 非核心实体 `>= 60%`），高相关条目直接融入对应 Zone 2 星云与话题圆盘；对剩余 `independent` 独立自身记忆（`>= 6` 条时）去除渠道模板均值后复用球面 UPGMA 二次聚类，TF-IDF 自动命名（剥离 `B站看片:` 等前缀、量词碎片与 UP 主署名）并计算去偏置全 360° 语义方位角；前端彻底移除 `classifySelfBucket` / `SELF_CLUSTER_PRIORITY` 渠道硬桶与 4 桶上限，支持最多 12 个轻盈独立主题星云 360° 避障分布、话题视图独立命名圆盘与 Web Worker 零漂移往返。
- **Zone K 知识库 ↔ 记忆实体 / 小本本跨模态关联（`knowledge_store.py`、`knowledge_ingestor.py`、`inspector_app.py`、`diagnostics.py`、`knowledge_ring.js`、`views_knowledge.js`、`constellation.js`、`graph_hud.js`、`preview_galaxy_constellation.py`、`docs/API_CONTRACT.md`）**：新增加密持久化字段 `related_memory_ids`（白名单前缀 `notebook:`/`note:`/`fact:`/`self:`/`entity:`，含 `notebook:main` 别名自动解析至主小本本）、`PATCH /api/knowledge/docs/{doc_id}` 支持更新 `entities`/`related_memory_ids` 并失效星图缓存、新增只读 `GET /api/knowledge/link-targets`（小本本置顶）；星图 Section 8 自动发现 `title + summary + tags` 实体提及（`knowledge_entity`）并以 `gemini-embedding-2` 多模态 `768d` 单位向量余弦直连内星系 `notebook`/`note`/活跃 `fact`/`self_fact`（新增 `knowledge_memory` 弧线，跨模态 `>= 0.52` / 纯文本 `>= 0.62`，Top-3 防蜘蛛网，外环加权角度停靠），知识库上传表单与详情侧边栏支持一键关联小本本与实体/记忆管理。

**线上实测与验证**　本地 RAM-disk 全量回归全绿：`ruff check src scripts tests` & `ruff format --check` 全过、Python `pytest -q` **566 passed, 0 failed**（22.92s）、JS `node --test tests/*.test.mjs` **111 passed, 0 failed**（570ms）。DX4600 离线只读 UID `10001` 冒烟 `SMOKE_OK`，容器 `(healthy)`，`127.0.0.1` 与 `100.64.0.1` 双端口 `12150`/`12151` `healthz` 均 `200`，未鉴权 `/api/graph/constellation?tier=galaxy` 与 `/api/knowledge/link-targets` 严格 `401`；`src/hakimi_memory/` 全部 **90 个**运行文件四端 SHA-256 100% 一致（聚合指纹 `b1fc609335bb`）。线上实库核验：`tier=galaxy` 计入遥测后 **`5,378` 节点（`1,656 + 3,722`）与 `tier=full`（`5,378`）差值为 `0`**、**`7,209` 边（`2,258 + 2,206 + 2,745`）与 `tier=full`（`7,209`）差值为 `0`**；热命中 `tier=galaxy` **`9.07 ms`**（`1,409,039 B` gzip，`ETag` 命中）、`tier=full` **`29.93 ms`**；线上 `Self` 记忆 `80` 条（`24` 归巢 + `56` 自动拆为 `8` 个独立语义主题星云）；`Zone K` 产出 `134` 条 `knowledge_entity`（`64` 显式 + `70` 自动提及）与 `129` 条 `knowledge_memory`（`102` 语义 + `27` 跨模态）；`/api/knowledge/link-targets` 返回 `200`（`138.2 ms`，首位即小本本）；`/api/checkup` `97 / 100`（`storage_security=ok`，`7/8 ok`，仅 1 条新对话 `duplicate_facts` 轻提示）。回退包：`/volume2/docker/hakimi/memory/rollbacks/self-homing-zonek-20261220-91d3433/`（`old.id` `32fa8d098ebf`、`new.id` `f5fa1548524d`、`rollback.sh`，旧镜像 `hakimi-memory:before-self-homing-zonek-20261220-91d3433`）。

## 2026-12-20 12:12 DX4600 修复 `tier="galaxy"` 放大前左上角节点/连线计数、时间轴与总览统计一致性（`constellation-stats-20261220`）

**发布范围**　在 `constellation-perf-20261220`（`f543314`）基线上合入修复提交 `74a869f`（`74a869fe34b1c52c820d93c4f03fbc749c9c3498`，8 文件）：
- 后端 `_slice_galaxy_from_full`（`diagnostics.py`）与预览代理 `_slice_galaxy_from_full_payload`（`scripts/preview_galaxy_constellation.py`）随 `tier="galaxy"` 附加轻量 `deferred_telemetry`（`event_births`、`event_only_edges`、`kept_to_event_edges`、`event_issue_indices`），并对纯 `qq_group` 证据事实标注 `all_qq_group_evidence: true`（由 `galaxy_layout.js` 的 `isAllQqGroupEvidence` 消费，保证双黑洞 `core_affinity` 合成连线在 `galaxy`/`full` 两档完全一致）。
- 前端 `ConstellationGraph.getVisibleCounts()`（`constellation.js`）跳过临时占位边 `projected_conversation`（并改入 `coreAffinityAdjacency` 避免污染 `onlyIssues` 过滤）并按当前图层、分区、`showKnowledgeRing`、`onlyIssues` 与 `asOfTs` 时间游标精确累加延迟原话节点及连线；同步补齐 `graph_hud.js`（时间轴 64 柱直方图、`showScaleStatus` 总数显示、切换 `话题` 视图按需触发 `tier="full"`）与 `activity_window.js`（总览 14 天新增原话与新事实关联数）。

**线上实测与验证**　本地全量串行回归全绿：`ruff check/format --check .`（193 文件）、`pytest -q` **556 passed, 0 failed**、JS `node --test tests/*.test.mjs` **100 passed, 0 failed**。DX4600 热升级镜像 `hakimi-memory:constellation-stats-20261220-74a869f`（`sha256:32fa8d098ebf...`），离线 UID `10001` 冒烟 `SMOKE_OK`，容器 `(healthy)`，`12150`/`12151` `healthz` 均 `200`，`90/90` 运行文件四方 SHA-256 100% 一致（`fe8e40573e7c...`）。线上实库校验：`tier=galaxy` 计入遥测后 **`5,260` 节点（`1,579 + 3,681`）与 `tier=full`（`5,260`）差值为 `0`**、**`6,687` 边（`1,843 + 2,169 + 2,675`）与 `tier=full`（`6,687`）差值为 `0`**；热命中 `tier=galaxy` **`7.52 ms`**（`1,295,108 B` gzip）、`tier=full` **`6.63 ms`**；`/api/checkup` 保持 **`100 / 100 HEALTHY`**（`8/8 ok`、`0` 问题、`0` 冲突）。回退包：`/volume2/docker/hakimi/memory/rollbacks/constellation-stats-20261220-74a869f/`（`rollback.sh`，旧镜像 `hakimi-memory:before-constellation-stats-20261220-74a869f`）。

## 2026-12-20 11:56 DX4600 上线星图 9 项全栈性能架构重构（双画布 `0 FPS` 待机 + Worker 布局 + 空间网格 + `tier="galaxy"` LOD + 游标纯化 Gzip/ETag 缓存，`constellation-perf-20261220`）

**发布范围**　在 `checkup-calib-20261220`（`b16d6ea`）基线上合入 9 项星图全栈性能优化提交 `28a5a1b`（`28a5a1b8b28791d9e8e1c3c4792935a1809b4900`，12 文件：8 改 4 新增）及热路径实测微调提交 `7ea490a`（`7ea490a32d46a5f9cc9e26a4443eef38428a5039`，3 文件：消除热命中 `self_stats()` 重复解密并预编码伴随 `full` 载荷），仅通过轻量 Overlay 平滑重建 DX4600 `hakimi-memory` 容器（终态镜像 `hakimi-memory:constellation-perf-20261220-7ea490a`，`sha256:597df2a5b497...`），未触碰 `.env`、`compose.yaml`、`/run/secrets`、`hakimi-surf`、其余容器、`~/Documents/Antigravity`、Google Drive 与 Layer 0 `events` 不可变原话表。

**9 项全栈性能架构升级**
1. **明暗双主题 `0 FPS` 静止自动休眠（`constellation.js`）**：将 `_hasActiveFlowOrbs` 移出 `_needsHighFps()`，新增 `IDLE_SLEEP_AFTER_MS = 1800` 与全交互/镜头/滤镜/可见性/主题 `wakeAmbient()` 唤醒，静止 1.8 秒后在 Dark 与 Light 双主题下完全停帧至 `0 FPS`。
2. **有界星云/黑洞光晕精灵 LRU 与玻璃拟态减负（`constellation.js`、`styles.css`）**：`_nebulaSpriteCache` 改用相对坐标键 + `28` 项 LRU（淘汰/销毁清零 canvas 后备存储），新增 `12` 项 `_coreGlowSpriteCache` 预烘焙双黑洞径向光晕；HUD 玻璃层优化为 `blur(12px)` + GPU 层提升（`translateZ(0); backface-visibility: hidden`），弹出层父容器零 `overflow: hidden`/`contain: paint`。
3. **双层 `<canvas>` 静动分离架构（`index.html`、`styles.css`、`constellation.js`）**：新增 `#constellation-overlay-canvas`（`pointer-events: none; z-index: 1`），静止帧命中 `_lastBaseSceneSig` 时 Base Canvas `0` 重绘，仅刷新准星/检索线/流光/X-Ray 动态叠加层，并完整保留单画布回退路径。
4. **帧内零重复扫描与 `O(1)` 标签占位碰撞（`spatial_index.js`、`constellation.js`）**：引入 `_visibilityRev` 缓存会话/知识统计、静止帧标签布局缓存及 `ScreenOccupancyGrid` `O(1)` 矩形/星点碰撞判定。
5. **`O(1)` 空间网格拾取与指针零回流（`spatial_index.js`、`constellation.js`、`graph_hud.js`）**：`SpatialNodeGrid` 替换线性命中扫描（保持逆序并列与双黑洞优先级一致），非拖拽 `pointermove` 合并至 `rAF` + 缓存画布矩形，彻底移除 `document.elementFromPoint` 强制同步回流。
6. **高分屏自适应 DPR 像素封顶（`spatial_index.js`、`constellation.js`）**：`computeAdaptiveDpr` 在 `ConstellationGraph` 与 `AmbientStarfield` 上将单画布物理像素封顶在 `4.2M`（`maxDpr=2`），降低 4K/Retina 填充率开销。
7. **`tier="galaxy"` LOD 懒加载架构（`diagnostics.py`、`inspector_app.py`、`preview_galaxy_constellation.py`、`graph_hud.js`）**：Stage-2 默认请求 `tier="galaxy"`（剔除 `3,676` 颗原话星尘并投影去重 `fact -> conversation` 证据边 `proj_ev:*`），前端 `ensureFullEventsLoaded` 单飞按需在缩放（`zoom >= 1.22`）、点击会话/投影边、开启原话层或 Spotlight 命中 `event:*` 时无缝升舱 `tier="full"`。
8. **零 DOM Web Worker 离主线程星系布局与严格 CSP（`galaxy_worker.js`、`galaxy_worker_client.js`、`constellation.js`、`inspector_app.py`）**：`setDataAsync` 将 `>=80` 节点星系物理布局派发至原生 ES Module Worker 并以 Transferable `Float32Array` 零拷贝回传（含单调 `_layoutSeq` 防乱序与冷加载 `indexTopics` 星云色相一致）；`CSP_HEADER` 增补 `worker-src 'self'`（零 `blob:`、零 `https://`）。
9. **游标纯化长效缓存 + 预编码 Gzip / `ETag` `304` + 伴随 `full` 预编码（`diagnostics.py`、`inspector_app.py`）**：消除 30 秒分桶强制过期（改为 `(owner_cursor, owner_fp)` 驱动的 `_live_expiry_memo` 与 0 字节 `-wal` 归一化），新增 12 项预编码 UTF-8 JSON + `gzip(level=2)` LRU、`ETag`/`If-None-Match` → `304 Not Modified`（严格保持 `Cache-Control: no-store`）；`7ea490a` 进一步移除热命中 `self_stats()` 重复解密（`-38 ms`）并结合 fp 级只读存储签名缓存与 `tier="galaxy"` 伴随 `full` 预编码，使首次升舱 `tier="full"` 也瞬时命中预编码 Gzip。

**DX4600 实库压测前后对比（2026-12-20 线上实测，`127.0.0.1:12151`）**

| 观测项 | 优化前（`b0ccfd2`） | 优化后（`7ea490a`） | 收益 / 结论 |
| --- | ---: | ---: | --- |
| Stage-2 默认节点 / 连线 | `tier=full`：`5,253` 节点 / `6,682` 边 | `tier=galaxy`：**`1,577`** 节点 / **`2,445`** 边（`deferred_events=3,676`） | 首屏星数 **`-70.0%`**，连线 **`-63.4%`** |
| Stage-2 传输体积（Gzip / Raw） | `2,050,092 B` / `8,921,101 B` | **`1,246,566 B`** / **`4,317,276 B`** | Gzip **`-39.2%`**，JSON **`-51.6%`** |
| Stage-2 热命中耗时 | `309.99 ms`（每 30s 失效回落 `4,029.97 ms`） | **`9.93 ms`**（冷首建 `4,325.50 ms`，`ETag` 命中） | 提速 **`31.2×`**（远低于 `<25 ms` 目标） |
| 条件请求 `If-None-Match` | 不支持（无 `ETag`） | **`6.60 ms`**（`HTTP 304`，`0 B`，`Cache-Control: no-store`） | 零字节复验 |
| `galaxy` 后首次 `tier=full` | `4,029.97 ms` 冷 / `309.99 ms` 热 | **`11.12 ms`**（`5,253` 节点 / `6,682` 边，`2,050,091 B` gzip） | 提速 **`27.9×`**（远低于 `<40 ms` 目标） |
| 静置 **32 秒** 后 `tier=galaxy` | 触发 30s 失效（`~4,030 ms`） | **`7.06 ms`**（`ETag` 仍为 `"3628cabe1691f9ad8f8c878a"`） | 彻底消除 30s 断崖（`<25 ms`） |
| CSP 与静态 Worker 资源 | 无 `worker-src` | `worker-src 'self'`（零 `https://`/`blob:`），3 个新 `.js` 全 `200` | 原生 Worker 零外链合规 |
| 线上全景体检 `/api/checkup` | `100 / 100 HEALTHY` | **`100 / 100 HEALTHY`**（`8/8 ok`，`total_issues=0`，`contradictions=[]`） | 零回归 |

**验证**　本地全量串行回归全绿：`ruff check/format --check .`（193 文件，0 告警）、`pytest -q` **555 passed, 0 failed**、JS `node --test tests/*.test.mjs` **99 passed, 0 failed**（含新建 `tests/galaxy_perf_engine.test.mjs` 8 项）。DX4600 离线只读 UID `10001` 冒烟（`SMOKE_OK`）通过，容器 `(healthy)`，`127.0.0.1:12150/v1/healthz` 与 `127.0.0.1:12151/api/healthz` 均 `200 OK`，未鉴权 `/api/graph/constellation?tier=galaxy` 严格 `401`；`src/hakimi_memory/` 全部 **90 个**运行文件在本地 Git（`7ea490a`）、NAS `/app/src`、容器 `/app/src` 与 `site-packages/hakimi_memory` 四端 SHA-256 100% 一致（聚合指纹 `3e1eff84f70b`）。

**回退**　DX4600 保留两段完整 `0700` 回退包：首段 `/volume2/docker/hakimi/memory/rollbacks/constellation-perf-20261220-28a5a1b/`（`old.id` `677be467adc5` [上线前 `b0ccfd2`]、`new.id` `60696cbe44d9`、`before/` 与 `rollback.sh`，旧镜像 `hakimi-memory:before-constellation-perf-20261220-28a5a1b`）；终段 `/volume2/docker/hakimi/memory/rollbacks/constellation-perf-20261220-7ea490a/`（`old.id` `60696cbe44d9`、`new.id` `597df2a5b497`、`before/` 与 `rollback.sh`，旧镜像 `hakimi-memory:before-constellation-perf-20261220-7ea490a`）。仅回退代码与镜像，绝不覆盖在线数据卷。

## 2026-12-20 10:51 DX4600 上线全景体检误报校准与 10 对重复事实无损合流（`100 / 100 HEALTHY`，`checkup-calib-20261220`）

**发布范围**　在 `self-four-zone-20261220`（`c337908`）基线上合入两笔体检校准提交 `f867a48`（跨区 `self:` 取代指针、语音伴随豁免、镜像标签/不同日期里程碑误报过滤）与 `b0ccfd2`（常态规则 `consensus`/`rule`/`constraint` 与单次事件 `event` 切面消歧），仅通过轻量 Overlay 平滑重建 DX4600 `hakimi-memory` 容器（终态镜像 `hakimi-memory:checkup-calib-20261220-b0ccfd2`，`sha256:677be467adc5...`），未触碰 `.env`、`compose.yaml`、`/run/secrets`、`hakimi-surf`、其余容器、Google Drive 源文件与 Layer 0 `events` 不可变原话表。

**核心校准与无损治理**
- **体检误报校准（`diagnostics.py`、`test_checkup_calibration.py`、`test_contradictions_and_inspector_v2.py`）**：
  - `MemoryDiagnostics` 新增只读 `_preload_self_fact_ids()`（绝不新建 `self.sqlite3`，缺失表优雅降级），将合法跨区 `superseded_by="self:sf_*"`（`68` 条）纳入 `bitemporal_hygiene`（`cross_zone_self_supersedes` 指标）与 `graph_hygiene`（`historical_superseded_fact_entities`），悬空 `self:sf_*` 仍严格告警；
  - 收紧 `_extract_exclusive_assignments` 冒号规则（ASCII `:` 后须有空白并跳过 URL 与 `镜像|容器|标签|分支|提交|image|tag|commit` 产物前缀），对不同主题 `category="milestone"` 事实跳过 `exclusive_value` 误判冲突；
  - `_is_log_or_recap_fact` 豁免 `source="voice_companion"` 及 `语音伴随:`/`语音伴随：` 主题的空证据链告警（断链引用与常规事实保持严格）；
  - `_has_distinct_facet_conflict` 增补独立发布/镜像标签、互斥显式日历日期、低重合兄弟主题以及 `sim < 0.90` 下常态共识/规则（`consensus`/`rule`/`constraint`）与单次事件故事（`event`）切面消歧，同时保持 `sim >= 0.96`、同/子串主题及 `open_question`/`preference` 严格拦截。
- **10 对 Zone 2 历史重复/前态事实无损合流（`diag.supersede_fact(..., dry_run=False)`）**：
  - 按 `old -> canonical` 无损标记过时并合并 `evidence_event_ids`（零删原话、保留 `as_of` 双时态链）：`om_09fcfc6928a74d2084e0 -> om_30d1d903f2de4e369cad`（B站小号巡逻风控）、`om_5e3376c9aabe4f25b8be -> om_47e6d8a98a6c406c8d35` 与 `om_e05bd0f0c3c646b38d9d -> om_47e6d8a98a6c406c8d35`（GitHub 主分支推送对齐）、`om_34c4583b8ffd4a91ba08 -> om_429e23417e544dbc97b0`（星图升级合入上线）、`om_cecafb83fda74dd5a744 -> om_f3d5547af2b94569ab93`（学唱枝垂樱，同步清零同主题双时态冲突）、`om_3782cf4ef12544188658 -> om_b1635e0e1f2a4cc8aac4`（学唱雨爱）、`om_b711831127de49e69b3b -> om_90cc10801c9046f3b073`（goal-v22 升级上线）、`om_fc52db0b315a445281f7 -> om_c3ab9b1782bc4a23b0eb`（Hermes 实体抽取实测）、`om_09612979fcaf4c37a6f5 -> om_0cf466291b56448f80a6`（多设备 Token 监控与 DX4600 Hub）、`om_d40d8385b7fa4470b9f2 -> om_19e09da52ff146dca3bb`（一起玩 MC 约定）；
  - 合流窗口内 Layer 0 `events` 严格 `3,667 -> 3,667` 零删改，`semantic_facts` 总数 `638 -> 638`、`facts_active` `539 -> 529`、`facts_superseded` `98 -> 108`；完整保留跨天不同切面记忆 `om_c07ce9397484475da4aa`（`MC开启死亡不掉落`，`consensus`）与 `om_d95142cb85e14d2abcc9`（`MC死亡不掉落乌龙事件`，`event`）双活跃。

**验证**　本地全量串行回归全绿：`ruff check/format --check .`（193 文件）、`pytest -q` **550 passed, 0 failed**、JS `node --test` **91 passed, 0 failed**。DX4600 离线只读 UID `10001` 冒烟通过，上线后 `(healthy)`，`127.0.0.1:12150/v1/healthz` 与 `127.0.0.1:12151/api/healthz` 均 `200 OK`；`src/hakimi_memory/` 全部 **87 个**运行文件在本地 Git（`b0ccfd2`）、NAS `/app/src`、容器 `/app/src` 与 `site-packages/hakimi_memory` 四端 SHA-256 100% 一致（聚合指纹 `87443bd4e9b7`）。线上全景体检演进：**`64 / 100 critical`**（发布前：`duplicate_facts=23`、`orphan_evidence=1`、`bitemporal_hygiene=72`、`contradictions=3`）→ **`83 / 100 warn`**（`f867a48` 纯代码上线后：`6/8 ok`、`contradictions=0`）→ **`97 / 100 warn`**（10 对无损合流后仅余 1 对 MC 规则/事件误报）→ **`100 / 100 HEALTHY`**（`b0ccfd2` 上线且新到达的 1 轮实时原话 [`events=3,668`] 由后台归档完成后：**`8/8 ok`、`0 issues`、`0 conflicts`**，`embedding_coverage=100%` [`4,220/4,220`]，`storage_security=ok`，`MC开启死亡不掉落` 与 `MC死亡不掉落乌龙事件` 均确认 `is_active=true`）。已触发 `POST /v1/admin/export` 返回 **`200 OK`**（`files_rendered=8`、`drive_uploaded=8`）。

**回退**　保留两段完整 `0700` 回退包：首段 `/volume2/docker/hakimi/memory/rollbacks/checkup-calib-20261220-f867a48/`（含合流前校验通过的 10 库加密快照 `pre-dedup.vault` [`90,729,292` 字节，SHA-256 `e1a3d2f9f399dbf81f3b58f3362af70bae00c044e398fbddbdf3168df6df24e8`，Drive `1dwazNCUAUKk7MQcB65GFeaELXAsuHiIp`]、`dedup_report.json`、`preflight.json`、`postdeploy_prededup.json`、`postdedup_checkup.json`、`old.id` `b094d948f5ae`、`new.id` `fde38c341db4`、`before/` 与 `rollback.sh`，旧镜像 `hakimi-memory:before-checkup-calib-20261220-f867a48`）；终段 `/volume2/docker/hakimi/memory/rollbacks/checkup-calib-20261220-b0ccfd2/`（含 `old.id` `fde38c341db4`、`new.id` `677be467adc5`、`postdeploy_final_checkup.json`、`before/` 与 `rollback.sh`，旧镜像 `hakimi-memory:before-checkup-calib-20261220-b0ccfd2`）。

## 2026-12-20 09:49 DX4600 上线四区自身记忆架构（`Self` 独立区 + 单星双面有机星云 + `Zone 1` 演化 + 可逆 `migrate-self-v2` 迁移，`self-four-zone-20261220`）

**发布范围**　跨仓锁步上线 `hakimi-memory`（`a567cf4`，38 文件）与 `hakimi-surf`（`0ed4c0d6b574`，28 文件；`persona.py`/`bot_server.py` 0 字节改动）。在 DX4600 上平滑重建 `hakimi-memory`（`hakimi-memory:self-four-zone-20261220-a567cf4`，`sha256:b094d948f5ae...`）、热升级 `hakimi-surf-hakimi-bot-1`（`hakimi-surf-hakimi-bot:rev-0ed4c0d6b574`，`sha256:8b60cbdc10c6...`）与 `hakimi-surf-hakimi-plugin-minecraft-1`（`hakimi-plugin-common:rev-0ed4c0d6b574`，`sha256:f236533f5715...`，同步更新 `/volume2/docker/hakimi/surf/compose.yaml` 中该容器固定镜像标签）；已向 `/volume2/docker/hakimi/memory/secrets/tokens.env`（`HAKIMI_TOKEN_SURF_SELF`）与 `/volume2/docker/hakimi/surf/.env`（`HAKIMI_MEMORY_SELF_TOKEN`）下发共享隔离令牌（`sha256` 前缀 `97766d6d`，零明文日志），未触碰 `hakimi-admin`、`telegram`/`bilibili`/`hands` 等其余容器、`/run/secrets` 及 `Antigravity_Memory`。

**核心架构与接口**
- **四区 + Zone K 物理隔离存储**：在既有 `Zone 2`（`owner.sqlite3`）、`Zone 1`（`sessions/*.sqlite3`）、`Zone 0`（`world.sqlite3`）与 `Zone K`（`knowledge.sqlite3`）基础上，新增独立 **`Self` 区（`data/self.sqlite3`，`zone="self"`，`HAKIMI_TOKEN_SURF_SELF` / `token_surf_self`）**；`self_events` 具备 SQLite 不可变触发器，写入端对参与者/聊天记录/三维坐标执行写时机械降级至 `self_social` 并按 `domain_scope` 做 SQL 级跨域隔离，`session`/`world`/`workspace` 令牌访问 `/v1/self/*` 严格返回 `403`。
- **`Self` 与 `Zone 0` 脱敏投影与高信噪比命题蒸馏**：新增 `/v1/self/experiences`、`/v1/self/recall`、`/v1/self/facts`、`/v1/self/status` 及 `/v1/world/experiences/recall`、`/v1/world/experiences`；外发至 `Zone 0` `public_experiences` 经 Fail-Closed `scrub_public_projection` 门控拦截主人污染、玩家名、三维坐标、URL/IP、凭据及 `同服:`/`聊了「` 标记，并以 `lineage_id` 建立跨区溯源；`mc_distiller.py` 与 `hakimi-surf` 侧 `mc_common.py`/`play_brain_recap.py` 将原始 MC 流水与历史 B 站见闻蒸馏为自然第一人称中文命题并全局去重 `public_summary`；`self.sqlite3` 纳入加密冷备（绝不导出明文 Drive）。
- **`Zone 1` 容量修复、群记忆演化与可逆 `migrate-self-v2` CLI**：修正 512 上限计入墓碑/静默丢弃问题，改为活跃条数满额时自动降级低热度未锁条目为 `archived=1`；扩展 `relationship` 槽位与 `milestone`/`habit` 分类，支持语义合流并留存 `chronicle_revisions`/`profile_revisions` 与证据链保护裁剪；修复 `diagnostics.py` `_sql_var_chunk_size` 动态贴合 SQLite 变量上限；新增 `hakimi-memory migrate-self-v2`（默认 `--dry-run`，`--apply --manifest <path>` 在 100% 召回验证通过后将旧私有 Zone 1 标记为 `enabled=0, archived_owner_legacy=1` 而零删库，`--rollback <manifest_path>` 无损回滚）。
- **单星双面星图与 `@Hakimi` 有机星云视图**：修复 `diagnostics.py` 及前端将 Telegram/QQ 私聊误标为“群”的缺陷，解析标准 5 段 `scope` 动态渲染 `QQ 群 <id>`、`Telegram 私聊 <id>`（含 `· 归档` 标记）；星图将同源 `public_experience` 直接折叠至 `self:<id>`（`has_public_lens` + `public_summary`，零外圈重复 `pubexp:` 星，切换 `公共世界 (Z0)` 时以祖母绿公开透镜高亮），并将 `Self` 记忆以弯曲旋臂昴星团星云自然排布于 `@Hakimi` 半球。

**上线验证与历史迁移**
- **双仓全量回归**：`hakimi-memory` `ruff`（193 文件）、Python 全量 `545 passed, 0 failed`、JS 全量 `91 passed, 0 failed`；`hakimi-surf` `ruff`（660 文件）、`scripts/test_fast.sh`（排除 3 项未改动文件的 `origin/main` 既有债）`3820 passed, 0 failed, 2 skipped`；`tencent-cloud-KR` 构建并全通 `smoke_container.py` 与 `hakimi-plugin-common` 离线只读冒烟。
- **线上部署与隔离核验**：`hakimi-memory` 离线只读 UID 10001 冒烟通过，上线后 `(healthy)`；`src/hakimi_memory/` 全部 **87 个**运行文件在本地、NAS `/app/src`、容器 `/app/src` 与 `site-packages` 四端 SHA-256 100% 一致（聚合指纹 `1a1c91ad9f09`）；`127.0.0.1` 与 `100.64.0.1` 双端口 `12150/12151` 均 `200 OK`；四区鉴权矩阵实测无令牌 `/v1/self/status` `401`、`world`/`session` 令牌访问 `/v1/self/status` 均 `403`、`self` 令牌 `200`、`world` 召回 `/v1/world/experiences/recall` `200`；`hermes-agent` 发现全部 **13 项** MCP 工具；`hakimi-bot`（`12141/healthz` `200`）与 `hakimi-plugin-minecraft` 均 `(healthy)`，容器内实测 `MemoryServiceClient` 四区全通（`self_facts_count=78`，`mc_self_recall_hits=3`，`world_pub_recall_hits=3`）；Mac 经 Tier-2 Mesh 实测 `session_start_context` 返回 **`613.5 ms`**（`offline=False`、`recall_mode=hybrid_semantic`、`cursor=7972`）。
- **可逆迁移 `migrate-self-v2 --apply` 实测**：仅作用于两份旧主人私聊库（`home:onebot:3554766829:private:875631563`、`home:telegram:9101002957:private:7634350007`；2 个 QQ 群 `879101013`/`980152452` 保持 `enabled=True` 零影响），`verified=true` 100% 通过召回验证（`missing_*=[]`、`leaked_*=[]`）：写入 **`78` 条 `Self` 事实**（162 条原始 MC → **17 条**精炼命题，含 `14` `self_personal` + `3` `self_social` + `9` 公开切面；历史 B 站见闻提升 **61 条**）、**`70` 条 `Zone 0` 公开经历**（单星双面折叠 `standalone_pubexp=0`）、Zone 2 标记旧 MC 事实过时 `68` 条、无损补回历史私聊原话 **`1,241` 轮**与非 MC 事实 **`62` 条**；执行多区 `768d` 语义向量补齐后 `self_facts`（`78/78`）、`facts`（`540/540`）、`notebook`/`notes`/`workspaces`/`knowledge` 均达 **100%** 语义覆盖，`storage_security=ok`。
- **待跟进体检项（非阻塞）**：迁移后全景体检暴露两项已知后续优化：① `diagnostics.py` 的 `bitemporal_hygiene` 尚未将跨区 `superseded_by="self:sf_*"`（68 条）视作有效跨区指针而计为 `broken_superseded_ref`；② 补回的 1,241 轮历史 `archived` 私聊原话中尚有 `1,109` 条处于 `legacy_hash`（待按需补齐 `archived` 事件的 E1 语义向量）。

**回退**　`hakimi-memory` 回退目录 `/volume2/docker/hakimi/memory/rollbacks/self-four-zone-20261220-a567cf4/`（`0700`，含上线前校验通过的加密备份 `preflight.vault` [`81,044,492` 字节，SHA-256 `d9539432...`]、`old.id` `7ff236c14cdf`、`new.id` `b094d948f5ae`、`before/`、`migrate_self_v2_dry_run.json`、`migrate_self_v2_manifest_20261220.json` 与 `rollback.sh`，旧镜像标为 `hakimi-memory:before-self-four-zone-20261220-a567cf4`；数据迁移可通过 `hakimi-memory migrate-self-v2 --rollback /app/data/migrate_self_v2_manifest_20261220.json` 无损回滚）；`hakimi-surf` 回退目录 `/volume2/docker/hakimi/surf/rollbacks/self-four-zone-20261220-0ed4c0d6b574/`（含 `old_bot.id` `a20fb3ed8a27`、`old_mc_plugin.id` `f9d1519c7948`、`compose.yaml.before`，旧镜像标为 `hakimi-surf-hakimi-bot:rollback` 与 `hakimi-plugin-common:rollback-minecraft`）。

## 2026-12-19 22:09 DX4600 上线知识舱 PDF、置顶与体检修复（`191160b`）

**发布范围**　基于 `e3f14f4`，仅重建 `hakimi-memory`。新导入的 PDF 按页树归并内容流，保留空白页的位置，超过 6 页仍跳过原生多模态嵌入。搜索后置顶或取消置顶保留当前文档和切片。体检在只读快照里逐个读取知识舱密文的 6 字节前缀。未变更依赖、网络或数据库结构，未重新嵌入历史文档。

**本地验证**　提交副本通过 Ruff 检查、91 项 Node 测试和 667 项 Python 测试（另有 16 个子测试通过）。与基线相同，唯一失败项为 `test_all_layers_without_a_sql_parameter_ceiling`，本次保留原有 SQL 批量逻辑。Chrome 桌面和手机宽度下验证了置顶、取消置顶、切换切片和归档后回退。12 个 1 MiB 合成附件的体检期间，`tracemalloc` 峰值由 16.03 MiB 降至 0.034 MiB。

**隔离验证**　将 9 个库的加密快照恢复到断网容器的临时目录，初始化和星图查询前后 66 张表行数一致。临时样本通过 1、6、7 页 PDF 分流测试和大附件前缀异常检测，使用模拟向量服务。

**线上验证**　镜像 `hakimi-memory:knowledge-fixes-20261219-191160b`（`7ff236c14cdf`）健康。82 个运行文件在 Git、NAS 源码目录、容器源码及安装包中一致。Edge 原标签页刷新后显示 30 篇文档、90 个切片、向量覆盖率 100%，静态版本 `10bdc2d3b29a0341`。存储体检正常，未认证的知识统计与星图请求均返回 401。Hermes MCP 能发现知识读写工具。组网双端口与公网 API 健康检查均返回 200。NAS 本机通过局域网地址自测正常，当前 Mac 直连该地址在切换前后均无响应。

**回退**　DX4600 的 `/volume2/docker/hakimi/memory/rollbacks/knowledge-fixes-20261219-191160b/` 保留已校验的 `preflight.vault`、源码、清单及 `rollback.sh`。脚本会核对当前版本，只恢复此次改动的源码、测试和旧镜像 `b29d8ba8fd12`，保留在线数据。

## 2026-12-19 21:02 DX4600 上线全仓 17 项代码审查修复（Zone K 大资产/熔断/缓存/CSRF/星图 LOD 与小 Air 节流，`review-remediation-20261219`）

**发布范围**　在 `adaptive-lod-20261219`（`3f066b268417`）基线上合入全仓 17 项代码审查修复（主提交 `d321a31`，共 43 个文件，并已关闭本地 `:18151–18159` 全部临时预览代理），同步 `src/`、`scripts/`、`tests/` 与 `docs/` 至 DX4600 `/volume2/docker/hakimi/memory/app/`。仅平滑重建 `hakimi-memory` 容器，未触碰 `clients/`、本机 `memory-keeper` 插件、`.env`、`compose.yaml`、`compose.tailscale.yaml`、`/run/secrets`、在线 SQLite 数据库及所有关联容器。

**核心变更**
- **Zone K 蒸馏稳健性、加密大资产与 MCP 安全边界（`pipeline/{knowledge_distiller,knowledge_ingestor}.py`、`storage/knowledge_store.py`、`api/{routes_knowledge,mcp_server}.py`、`scripts/migrate_embeddings_v2.py`、`diagnostics.py`）**：仅对网络/429/5xx 触发蒸馏器冷却熔断，客户端 4xx（`400/401/403/404/422`）立即报错不锁熔断；补全 `>6` 页 PDF 长文本切片与有界 Flate 解压防解压炸弹；新增独立加密表 `knowledge_assets`（`>64 KB` 媒体二值外置加密存储 + 删文级联清理 + `GET /api/knowledge/docs/{doc_id}/asset` 鉴权流式回源 + `storage_security` 体检覆盖）；`migrate_embeddings_v2.py` 纳入 `knowledge.sqlite3` 重嵌，`memory_search_knowledge` / `memory_save_knowledge` 实施显式长度与参数边界校验。
- **异步响应防阻塞、星图缓存、安全防护与真实语义归簇（`retrieval.py`、`inspector_app.py`、`api/routes_owner.py`、`diagnostics.py`、`storage/{owner_events,owner_store}.py`、`topic_layout.py`、`docs/API_CONTRACT.md`）**：消除 `HybridRetriever`、`inspector_app` 及 `routes_owner` 中的事件循环同步阻塞调用；为 `FittedTopicModel` 与星图全量快照引入版本/TTL LRU 缓存，消除重复冷算；`conversation_titles` 写入补充 `overwrite=False` 保护防止重复回写覆盖既有星名；修复 SQLite 连接锁竞争与 N+1 查询；`notebook`/`note` 节点改用真实 768d 语义向量接入 `topic_vectors`（不再退化为占位向量）；补齐 `GET /api/knowledge/stats` 与 `API_CONTRACT.md` 契约文档；强化 Cookie 会话跨端口同 Host CSRF 校验（`Origin`/`Referer` 含端口比对，异常请求严格返回 `403 csrf_rejected`）。
- **星图外环对齐、星云双层 LOD 交接与小 Air 节能渲染（`inspector_ui/{constellation,galaxy_layout,knowledge_ring,nebula_labels,sky_motion,topic_map}.js`）**：修正外环 Zone K 知识星环 Stage-2 布局与核心坐标系对齐；补全星云双层 LOD 缩放交接逻辑及 `nebulaHitTargets` 精确命中区同步；Dark 静态待机态降频至 ~24fps 节流并启用视口外裁剪，降低 MacBook Air 空载功耗；隔离 `core_affinity` 语义引力域并修正 `@Hakimi` 1-Hop 高亮及 `chooseTopics` 并发竞态。
- **前端知识舱交互、大文件缩略图与主题令牌一致化（`inspector_ui/{views_knowledge,app,conversations}.js`、`inspector_ui/{studio,styles_knowledge}.css`）**：上传端采用 `<canvas>` 离线缩略图 + `/asset` 按需加载原图，规避大附件内存膨胀；修复 `views_knowledge.js` 列表/详情请求竞态、SVG 净化与 LaTeX 数学公式渲染边界；登出流程调用各视图 `.reset()` 彻底清空内存残留态；统一 `studio.css` 中 `.active-topics .topic-count`、`.kv-code-pre` 及浅色主题变量令牌。

**验证**　本地 `ruff check src tests scripts`、`ruff format --check src tests scripts`（133 files）、`git diff --check`、`node --check`（21/21 JS 文件且零 `innerHTML`/`outerHTML`/`insertAdjacentHTML`）、Python 分批单测（`143 + 13` 项）与前端 Node 单测（`62/62` 项）全绿。DX4600 上线镜像 `hakimi-memory:review-remediation-20261219`（`sha256:b29d8ba8fd12793f6ed4d824e638571cdda5c54fc07473172de8763987042984`），断网只读 UID `10001` 容器冒烟通过（`MemoryService` 初始化、`conversation_titles` `overwrite=False`、Zone K `>64 KB` PNG 加密二值读写及级联删除、`storage_security=ok`、`build_constellation_graph` core/full、`mcp_tools=13`），容器状态 `healthy`。`src/hakimi_memory/` 全部 **82 个**运行文件在本地、NAS `/app/src`、容器 `/app/src` 与 `site-packages/hakimi_memory` 四端 SHA-256 100% 一致（聚合指纹 `3dc488c21918`）。`127.0.0.1:12150/v1/healthz`、`127.0.0.1:12151/api/healthz`、`100.64.0.1:12150/v1/healthz`、`100.64.0.1:12151/api/healthz` 及更新静态资源（含严格 CSP）均 `200 OK`；未认证 `/api/graph/constellation?tier=core` 与 `/api/knowledge/stats` 严格返回 `401`，跨端口 CSRF 探针（`Origin: http://127.0.0.1:19999`）严格返回 `403 csrf_rejected`；实库 `GET /api/knowledge/stats` 为 `30` 篇文档 / `90` 分块 / `100%` 向量覆盖；实库星图 `tier=core` `1,127` 节点（`1200.7 ms`，`nb_note_sem=20/20` 全量真实语义归簇）、`tier=full` `3,744` 节点 · `4,909` 连线（冷查 `2566.7 ms` → 缓存热查 **`375.1 ms`**，提速约 `6.8×`；`topic_map.group_count=19`、`Zone K` `30` 节点、`conv_titled=231/231`）；`docker exec hermes-agent hermes mcp test hakimi-memory` 发现全部 **13 工具**；Mac 实测 `session_start_context` 热查返回 **`581.6 ms`**（`tier=mesh`、`offline=false`、`recall_mode=hybrid_semantic`、`cursor=6277`）。

**回退**　DX4600 回退目录 `/volume2/docker/hakimi/memory/rollbacks/review-remediation-20261219/`（`0700`，含 `old.id` `3f066b268417`、`new.id` `b29d8ba8fd12`、`src-at-cutover/`、`clients-at-cutover/`、`scripts-at-cutover/`、`pyproject.toml.before`、`README.md.before`、`API_CONTRACT.md.before`、`HANDOFF.md.before`、`source-before.sha256`、`release.sha256` 及仅回退代码和镜像、绝不覆盖在线数据库的 `rollback.sh`，旧镜像标为 `hakimi-memory:before-review-remediation-20261219`）。

## 2026-12-19 19:31 DX4600 上线自适应球面聚类 + 双层 LOD 星系、会话节点概括星名与时间轴防跳修复（`adaptive-lod-20261219`）

**发布范围**　在 `zonek-observatory-20261219`（`7a3adc485e3f`）基线上快进合入 `feat/adaptive-lod-galaxy`（`43b6056`）至 `main`（并已关闭本地 `:18155` 临时只读代理及删除临时特性分支），同步 `src/`、`tests/` 与 `docs/` 至 DX4600 `/volume2/docker/hakimi/memory/app/`。仅平滑重建 `hakimi-memory` 容器，未改动 `clients/`、本机 `memory-keeper` 插件、`.env`、`compose.yaml`、`compose.tailscale.yaml`、`/run/secrets`、在线 SQLite 数据库（含已导入 `Zone K` 的 21 份全 5 模态知识文档与 81/81 语义分块）及所有关联容器。

**核心变更**
- **自适应球面 UPGMA 聚类与双层 LOD 星云架构（`topic_layout.py`、`inspector_ui/{galaxy_layout,topic_map,constellation,nebula_labels}.js`）**：用 3 阶段自适应球面聚类（微簇提取 → 规模无偏球面平均链接 UPGMA → 正半球球面轮廓系数在 `k ∈ [2, 20]` 寻优）替换硬编码 `k ≤ 10`；前端引入项目锚点归并（`coalesceRelatedNebulae`、`isDistinctSiblingRepoPair` 保护 `hakimi-memory`/`hakimi-surf`/`hakimi-sanctuary` 兄弟仓隔离）、次级关键词 `·` 消歧（消除机械 `" 1"`/`" 2"` 后缀）与 `neb.subClusters` 双层缩放 LOD（在「原版」内嵌与「外排」引线双模式下均按缩放阈值丝滑展开/收拢子星云，并在历史回放中严格遵守 `asOfTs` 防未来词泄露）。
- **整场会话节点概括星名（`storage/{owner_schema,owner_events,archive_plan}.py`、`pipeline/{fact_extractor,archiver}.py`、`diagnostics.py`、`inspector_ui/{conversations,constellation}.js`）**：`owner.sqlite3` 新增 Fernet 加密表 `conversation_titles`（纳入 `storage_security` 体检与密钥拦截校验），归档抽事实 Prompt 零额外 LLM 调用顺带产出可选 `conversation_title` 并原子落库；后端 `synthesize_conversation_title` 与前端 `synthesizeConversationTitle` 对历史及未归档会话即时合成简洁星名并按 `cutoff` 隔离时间回放，同时提升多轮会话节点在缩放时的星名显现层级。
- **底部时间轴防跳修复（`inspector_ui/{styles.css,graph_hud.js}`）**：锁定 `.timeline-info` 固定宽度（`132px`，窄屏 `116px`/`106px`）并启用 `tabular-nums`，在 `LIVE` 与历史回放态间保持 `#timeline-slider` 轨道宽度恒定，消除拖动进度条时的反复跳跃。

**验证**　本地 `ruff check .`、`ruff format --check .`（183 files）、`git diff --check`、`node --check`、Python 定向单测 `63 passed` 及前端定向单测 `39/39 passed` 全绿。DX4600 上线镜像 `hakimi-memory:adaptive-lod-20261219`（`sha256:3f066b2684176416cdc4434e973cf01630db3ec230d5c129a16bcadf56b27e6f`），断网只读 UID `10001` 容器冒烟通过（`group_count=3`、`storage_security=ok`、`mcp_tools=13`，加密 `conversation_titles` 读写与标题合成正常），容器状态 `healthy`。`src/hakimi_memory/` 全部 **82 个**运行文件在本地、NAS `/app/src`、容器 `/app/src` 与 `site-packages/hakimi_memory` 四端 SHA-256 100% 一致（聚合指纹 `171006355eca`）。`127.0.0.1:12150/v1/healthz`、`127.0.0.1:12151/api/healthz`、`100.64.0.1:12150/v1/healthz`、`100.64.0.1:12151/api/healthz` 及全部 6 项更新静态资源（含严格 CSP）均 `200 OK`，未认证 `/api/graph/constellation?tier=core` 严格返回 `401`；`docker exec hermes-agent hermes mcp test hakimi-memory` 发现全部 **13 工具**；DX4600 实库星图实测 `tier=core`（`1,111` 核心节点）与 `tier=full`（`3,706` 节点 · `4,801` 连线）均启用自适应聚类 **`topic_map.group_count=19`**，**`228/228`** 整场会话节点均带概括星名，**`Zone K` 26 节点**完整保留；Mac 实测 `session_start_context` 返回 **`726.8 ms`**（`offline=false`、`recall_mode=hybrid_semantic`、`cursor=6237`）。

**回退**　DX4600 回退目录 `/volume2/docker/hakimi/memory/rollbacks/adaptive-lod-20261219/`（`0700`，含 `old.id` `7a3adc485e3f`、`new.id` `3f066b268417`、`src-at-cutover/`、`clients-at-cutover/`、`scripts-at-cutover/`、`pyproject.toml.before`、`README.md.before`、`API_CONTRACT.md.before`、`HANDOFF.md.before`、`source-before.sha256`、`release.sha256` 及仅回退代码和镜像、绝不覆盖在线数据库的 `rollback.sh`，旧镜像标为 `hakimi-memory:before-adaptive-lod-20261219`）。

## 2026-12-19 17:17 DX4600 上线 Zone K 独立多模态知识舱、Observatory 星图合流与纯净双生黑洞体验（`zonek-observatory-20261219`）

**发布范围**　在 `emb2-cutover-20261219`（`26d59ecb98ee`）基线上快进合入 `codex/memory-observatory`（`ddb7d87`）与 `feat/zone-k-knowledge-vault`（`570590a..dc20d70`）至 `main`（并已清理临时 worktree `/Users/boiser/Projects/hakimi-memory-zone-k-wt`、合并后本地分支及 `:18151`/`:18152`/`:18155` 本地预览进程），同步 `src/`、`clients/`、`scripts/`、`tests/`、`docs/`、`pyproject.toml`、`README.md` 与 `.env.example` 至 DX4600 `/volume2/docker/hakimi/memory/app/`，同步更新本机 `~/.gemini/config/plugins/memory-keeper/scripts/hakimi_thin/client.py`（保持 `~/.hakimi-memory/config.json` 与 `0600` 权限不变）。仅平滑重建 `hakimi-memory` 容器，未触碰 `.env`、`compose.yaml`、`compose.tailscale.yaml`、`/run/secrets`、在线 SQLite 数据库及所有关联容器。

**核心变更**
- **Zone K 独立多模态知识舱与常驻星环（`storage/knowledge_store.py`、`pipeline/{knowledge_distiller,knowledge_ingestor}.py`、`api/routes_knowledge.py`、`api/mcp_server.py`、`inspector_ui/{knowledge_ring,views_knowledge}.js`、`styles_knowledge.css`、`docs/API_CONTRACT.md`）**：新增物理隔离加密库 `data/knowledge.sqlite3`（绝不注入 `SessionStart` 预召回、对 `world`/`session`/`workspace` Token 严格 `403`，纳入加密备份/恢复校验），支持 Markdown/PDF/LaTeX/代码/图片多模态入库、严格自动知识蒸馏与 CJK FTS5 + 768d 语义混合 RRF 检索；MCP 新增 `memory_search_knowledge` 与 `memory_save_knowledge`（总计 **13 项**工具）；Inspector 新增「知识舱」视图与常驻外环光学星芒知识星环（`zone=4` 投影，零影响内环 `topic_map` 聚类）。
- **Observatory 可切换标注与活跃度视图（`nebula_labels.js`、`activity_window.js`、`explorer_controls.js`、`sky_motion.js`、`studio.css`）**：合入可切换外引/内嵌星云标注、14 日活跃度窗口与响应式探索视图，同时将内嵌星云标题改为纯非交互星图标注（移除悬停按钮框与误触命中区）。
- **纯净双生黑洞星海体验（`constellation.js`、`galaxy_layout.js`、`graph_hud.js`）**：
  - 展示层双黑洞潮汐桥接（`synthesizeBinaryCoreTidalEdges`，零改 SQLite、零污染 1-Hop 检索）：为偏好/决策/人设羁绊/助手协同事实及 15 则常青小本本补充主次分层潮汐引力弧线，并在右侧属性栏与关联列表按优先级透明展示；
  - 帧限幅单调入流时钟（`_inflowClockMs`，单帧上限 `34ms`）+ 跨 Stage-1→Stage-2 保留在飞节点 + Stage-3 后台体检延后至 `950ms`，根治后加载星尘半空截停；
  - 星系视图改为默认隐藏节点间白线（与双黑洞/外环知识星一致，仅悬停/选中/检索/X-Ray 时显现，话题图谱模式保持不变），并将第二颗黑洞核心统一命名为 **`Hakimi`** / **`@Hakimi`**（保留底层 `meta.entity_name="哈基米"` 与 `geminy` 别名解析）。

**验证**　本地 `ruff check` 与 `ruff format --check`（171 files）、`git diff --check`、`node --check` 及定向微测全绿（合流前全量 Python 643 项 + 前端 62 项单测均已通过）。DX4600 上线镜像 `hakimi-memory:zonek-observatory-20261219`（`sha256:7a3adc485e3f0a2fbe3518309f91908bbcc59de80247ae75659b36b4a5da59e5`），断网只读 UID `10001` 容器冒烟通过（`mcp_tools=13`，Zone K 写入/混合检索与星图 `knowledge_card` 投影正常），容器状态 `healthy`。`src/hakimi_memory/` 全部 **82 个**运行文件在本地、NAS `/app/src`、容器 `/app/src` 与 `site-packages/hakimi_memory` 四端 SHA-256 100% 一致（聚合指纹 `880b2d204936`）。`127.0.0.1:12150/v1/healthz`、`127.0.0.1:12151/api/healthz`、`100.64.0.1:12150/v1/healthz`、`100.64.0.1:12151/api/healthz` 及新版静态资源（`constellation.js`、`views_knowledge.js`、`styles_knowledge.css`，含严格 CSP）均 `200 OK`，未认证 `/api/graph/constellation?tier=core` 严格返回 `401`；`docker exec hermes-agent hermes mcp test hakimi-memory` 发现全部 **13 工具**；Mac 经 Tier-2 Mesh 实测 `session_start_context` 返回 `608.5 ms`（`tier=mesh (2)`、`offline=false`、`recall_mode=hybrid_semantic`、`cursor=6197`）。

**回退**　DX4600 回退目录 `/volume2/docker/hakimi/memory/rollbacks/zonek-observatory-20261219/`（`0700`，含 `old.id` `26d59ecb98ee`、`new.id` `7a3adc485e3f`、`src-at-cutover/`、`clients-at-cutover/`、`scripts-at-cutover/`、`pyproject.toml.before`、`README.md.before`、`API_CONTRACT.md.before`、`HANDOFF.md.before`、`source-before.sha256`、`release.sha256` 及仅回退代码和镜像、绝不覆盖在线数据库的 `rollback.sh`，旧镜像标为 `hakimi-memory:before-zonek-observatory-20261219`）。

## 2026-12-19 11:18 DX4600 全栈锁定切换 `gemini-embedding-2`（`global` / `768d` / 内联前缀 / 全库无损重嵌，`emb2-cutover-20261219`）

**发布范围**　在 `galaxy-20261219`（`548e3daa135a`）基线上跨仓同步升级 `hakimi-memory`（`2ae4a1d`）与 `hakimi-surf`（`f4e65e6`），仅更新 `hakimi-memory`（同步 `src/`、`clients/`、`scripts/`、`pyproject.toml`、`README.md`、`docs/`、`.env.example` 与 `.env` 三项嵌入配置）与 `hakimi-surf-hakimi-bot-1`（KR 构建并经 `smoke_container.py` 验机后导入 DX4600），实现零漂移锁步切换；未触碰 `hermes-agent`、`dx4600-tailscale`、隧道容器、Mac `memory-keeper` 插件及 `/run/secrets`。

**核心变更**
- **跨仓逐字节一致的内联前缀与批处理修复（`pipeline/embedder.py` ↔ `hakimi/vector_codec.py` & `embeddings.py`）**：默认切至 `gemini-embedding-2` + `vertex_embedding_location="global"` + `embedding_dim=768` + `embedding_query_task="question answering"`（`hakimi-surf` 计费单价同步调至 `$0.20/1M` 并覆盖前缀字节预留）。线上传输层幂等施加内联前缀（`RETRIEVAL_QUERY` → `task: question answering | query: {q}`，`SEMANTIC_SIMILARITY` → `task: sentence similarity | query: {q}`，`RETRIEVAL_DOCUMENT` → `title: {title_or_none} | text: {body}`），FTS5/词面分词器与 SQLite Vault 原文载荷严格保持无前缀。修复 P0-1 批处理融合问题：`len > 1` 批次封装为 `list[types.Content]`，无条件校验 `len(embs) == len(wire_texts)`；文档上限放宽至 `12000–14000` 字符（事件 `6000/3600/2400` 头尾采样，保留 `sample_head_tail_text` 默认签名）；缓存键按 `(model, dim, task_type, wire_text)` 隔离。
- **模型感知区域路由与文档-文档阈值校准（`embedder.py`、`provider_routing.py`、`retrieval.py`、`diagnostics.py`、`fact_extractor.py`、`session_store.py`、`dual_memory.py`）**：GA `gemini-embedding-2` 自动锁定 Vertex `global`（兼容保留 `gemini-embedding-001`/`-preview` 区域映射）；查询-文档召回门限保持不变，文档-文档余弦阈值按 `doc_doc_cos_threshold(..., delta=-0.03)` 微调（MMR `0.88→0.85`、重复检测 `0.86/0.90→0.83/0.87`、双时态覆盖 `0.80→0.77`、墓碑门限 `0.78→0.75`）。
- **多区幂等全量重嵌与本地云缓存自动失效（`scripts/migrate_embeddings_v2.py`、`owner_cloud_memory.py`）**：停机窗口内以只读根文件系统 UID `10001` 容器执行全量重嵌（耗时 `211.085s`，`total_failed=0`）：`owner.sqlite3` 重嵌 `notebook` `16/16`、`notes` `4/4`、`semantic_facts` `523/523`（活跃 `498` + 已替代 `25`）、`events` `2,320/2,320`（仅更新向量列，Layer 0 不可变触发器零触碰），清理 `10,162` 条旧 `001` 缓存并写入 `embedding_spec=gemini-embedding-2:768:question answering`（新缓存 `10,063` 条）；`sessions` 4 库 `500/500`、`workspaces` 2 库 `3/3`（严格 `use_owner_cache=False` 且保留时间戳与游标）；`AgyIndex` 清空 `7,201/7,201` 待嵌项（`7,214` 段落 + `32` 上下文向量，`pending=0`）。`hakimi-bot` 启动后自动清空 `owner_cloud_embed_cache.sqlite3` 中 `347` 条旧 `001` 缓存并回填 `171` 条 `emb2` 向量（`spec=gemini-embedding-2:768:question answering:v2`），随后同步完成本地兜底库重嵌（`owner_memory.sqlite3` `90/90`、`sessions/*/*.sqlite3` 4 库 `238/238`，全为 `768d` E1 向量）。

**验证**　本地双仓 `ruff check .` / `ruff format --check .` 全绿；`hakimi-memory` 全量 `483 passed` + JS `34 passed` + `eval_benchmark` `18/18`；`hakimi-surf` 定向回归 `150 passed` 与 KR `smoke_container.py` 通过。DX4600 上线镜像：`hakimi-memory:emb2-cutover-20261219`（`sha256:26d59ecb98ee860ab7aa56c5712ef41ce24e2d049e215b4091b0063f1dd5f9d0`）与 `hakimi-surf-hakimi-bot:rev-f4e65e61f85e`（`sha256:a20fb3ed8a27750abc7d2841d0391a37c72f8b0d360ed2e53051dcfc5a93e7ef`），离线只读 UID `10001` 容器冒烟与 `18/18` 基准全过。`src/hakimi_memory/` 全部 **70 个**文件在本地、NAS `/app/src`、容器 `/app/src` 与 `site-packages/hakimi_memory` 四端 SHA-256 100% 一致（聚合指纹 `eaca3868fcdf`）。上线实测 `127.0.0.1:12150/v1/healthz`、`127.0.0.1:12151/api/healthz`、`127.0.0.1:12141/healthz` 均 `200 OK`；`docker exec hermes-agent hermes mcp test hakimi-memory` 发现全部 **11 工具**。线上 `MemoryDiagnostics` 全景体检得分 **`85 / 100`**（`ok=7 / warn=1 / critical=0`；`embedding_coverage=100%` [`2,838/2,838` + `3/3` workspaces]、`contradictions=0`、`fragmented_facts=0`、`orphan_evidence=0`、`graph_hygiene=0`、`archive_backlog=ok`、`storage_security=ok` 全部 8 库校验通过；仅 `duplicate_facts` 报 `9` 对语义高相似对，其中 `2` 对 `≥0.9057`、`7` 对落于 `0.8707–0.8884` 跨话题 `0.90→0.87` 降阈带）。Mac 经 Tier-2 Mesh 实测 `session_start_context(context_hint="gemini-embedding-2 向量迁移与双黑洞星图")`：冷查 **`511.68 ms`**、热查 **`524.47 ms`**，两次均 `tier=mesh (2)`、`offline=false`、`recall_mode="hybrid_semantic"`（全程 `< 850 ms`，零词面降级）。

**回退**　`hakimi-memory` 回退目录 `/volume2/docker/hakimi/memory/rollbacks/emb2-cutover-20261219/`（`0700`，含切换前全 8 库加密 `VACUUM INTO` 快照 `pre-emb2.vault` [`77,314,360` 字节，SHA-256 `f813cc3fd96972e8e0ab3eda811bcaab85d4bab03a625a9461608b953e08d915`，隔离解密 `PRAGMA integrity_check` 全 `ok`]、`backup.sha256`、`integrity_check.json`、`migration_report.json`、`old.id` `548e3daa135a`、`new.id` `26d59ecb98ee`、`.env.before`、`src-at-cutover/`、`clients-at-cutover/`、`scripts-at-cutover/`、`source-before.sha256`、`release.sha256` 及 `rollback.sh`，旧镜像标为 `hakimi-memory:before-emb2-cutover-20261219`）；`hakimi-surf` 回退目录 `/volume2/docker/hakimi/surf/rollbacks/emb2-cutover-20261219/`（`0700`，含 `old.id` `39b48c6bcb04`、`new.id` `a20fb3ed8a27`、`.env.before`、一致性 SQLite 备份 `surf-sqlite-backup.tar.gz` 及拆包副本，旧镜像标为 `hakimi-surf-hakimi-bot:rollback`）。

## 2026-12-19 09:43 DX4600 上线双生黑洞语义星系、不规则旋臂星云、天文台微闪与三层渐进加载（`galaxy-20261219`）

**发布范围**　在 `embed-tune-20261218`（`ca2936b05637`）基线上快进合并 `feat/galaxy-blackhole-preview` 至 `main`（`fcf152d..7ed13d0`，并已清理临时预览 Worktree 与分支），同步 `src/`（`diagnostics.py`、`inspector_app.py`、`topic_layout.py` 及 `inspector_ui/{constellation.js,galaxy_layout.js,graph_hud.js,index.html,styles.css,topic_map.js}`）、`scripts/preview_galaxy_constellation.py`、`tests/` 与 `docs/API_CONTRACT.md` 至 DX4600 `/volume2/docker/hakimi/memory/app/`。仅平滑重建 `hakimi-memory` 容器，未改动 `clients/*`、Mac `memory-keeper` 插件、`.env`、`compose.yaml`、`/run/secrets`、在线 SQLite 数据库及所有关联容器。

**核心变更**
- **双生黑洞核心与不规则弯曲旋臂星云（`galaxy_layout.js`、`topic_layout.py`、`topic_map.js`）**：后端 `build_topic_map` 新增确定性 2D 语义流形坐标 `topic_coords` / `node_coords` 与余弦亲和矩阵 `topic_affinity`（零原始向量/原话正文泄露）；前端以 `BOISER × 哈基米` 双生超大质量黑洞为引力核心，破除“向日葵正圆饼”与圆形硬裁边，按弯曲旋臂脊线 + 昴星团式中心浓密边缘羽化（`u^1.95` + 软 `tanh` 羽化）+ ~17% 潮汐星流尾迹与 4～6 团拟合体积星云叶（`neb.lobes`）排布 4 区语义星系，并引入 `expectedNodeCount` 跨层尺度不变性避免渐进加载跳变。
- **深色 24fps 天文台微闪与 MacBook Air 省电优化（`constellation.js`、`styles.css`、`index.html`）**：移除深/浅色模式闭合几何椭圆描边环，将星云多叶体积雾预烘至 `≤ 360px` 离屏缓存（`_nebulaSpriteCache`，零每帧星云渐变开销）并加入世界坐标节点视口裁剪；深色模式复用现有 `24fps` 待机节拍实现恒星双谐波慢闪、地标星十字衍射星芒微呼吸及 ~13.5% 远景星尘稀疏慢眨眼（待机 `_needsHighFps() === false`，亮色纸质星图与 `prefers-reduced-motion` 保持静态）。
- **星图三层渐进加载（`diagnostics.py`、`inspector_app.py`、`graph_hud.js`、`docs/API_CONTRACT.md`）**：`GET /api/graph/constellation` 新增向后兼容参数 `tier=core|full`（默认 `full`）与 `include_checkup=true|false`（默认 `true`），保留 `max_*=0 -> 422` 校验。浏览器首屏先加载第 1 层核心星系骨架（`tier=core&include_checkup=false`，跳过 $O(N^2)$ 体检与原话解密并附带 `expected_node_count` 与事实向量 `topic_map`）→ 第 2 层无跳变柔和淡入全量原话星尘与会话轨迹（`tier=full&include_checkup=false`）→ 第 3 层后台异步拉取 `GET /api/checkup` 并原地挂载 `applyCheckupOverlay()`。

**验证**　本地 `ruff check .`、`ruff format --check .`（174 files）与 `git diff --check` 全绿；JS 定向单测（`tests/galaxy_layout.test.mjs`、`tests/topic_map.test.mjs`）通过 `23/23`；Python 定向单测（`test_constellation_scale.py`、`test_semantic_galaxy_layout.py`、`test_progressive_constellation.py`、`test_topic_layout.py`、`test_inspector_and_diagnostics.py`）通过 `28 passed`。DX4600 上线镜像 `hakimi-memory:galaxy-20261219`（ID `sha256:548e3daa135abab1455884b427dbe12f3f3a76947a2e4cd93623f2f8ccd06709`），断网只读 UID `10001` 冒烟通过，容器状态 `(healthy)`；`src/hakimi_memory/` 下全部 **70 个**运行文件在本地、NAS `/app/src`、容器 `/app/src` 与 `site-packages/hakimi_memory` 四端 SHA-256 100% 一致。经 Tailscale Mesh 实测 `100.64.0.1:12150/v1/healthz`、`100.64.0.1:12151/api/healthz` 及新版静态资源（`constellation.js`、`galaxy_layout.js`、`graph_hud.js`、`styles.css`）均返回 `200 OK`（含严格 CSP），未认证请求 `/api/graph/constellation?tier=core` 严格返回 `401`。DX4600 实库（`3,579` 节点 · `4,521` 连线）三层接口实测：第 1 层核心骨架 **`680.7 ms`**（`288.5 KB` gzip，`1,038` 核心节点，`10` 星云 `topic_coords`，`expected=3,354`）→ 第 2 层全量星尘 **`2,591.0 ms`**（`1,347.7 KB` gzip，`3,579` 节点 / `4,521` 连线）→ 第 3 层后台体检 **`5,453.0 ms`**（`health_score=86`，`ok=6 / warn=2 / critical=0`），相较旧版单次全量+同步体检约 `8.0 s` 阻塞耗时，首屏出星提速约 **11.8 倍**。

**回退**　DX4600 回退目录 `/volume2/docker/hakimi/memory/rollbacks/galaxy-20261219/`（含 `old.id` `ca2936b05637`、`new.id` `548e3daa135a`、`src-at-cutover/`、`clients-at-cutover/`、`scripts-at-cutover/`、`pyproject.toml.before`、`README.md.before`、`API_CONTRACT.md.before`、`source-before.sha256`、`release.sha256` 与仅回退代码和镜像、绝不覆盖在线数据库的 `rollback.sh`，旧镜像标为 `hakimi-memory:before-galaxy-20261219`）。

## 2026-12-18 22:03 DX4600 上线 SessionStart 850ms 语义嵌入预算调优与护盾后台暖缓存（`embed-tune-20261218`）

**发布范围**　在 `goal-v22-20261218`（`42c3c9624bc2`）基线上合并 2 笔本地 `main` 提交（`89bcee7`、`60ba85d`），同步 `src/`（`config.py`、`retrieval.py`、`api/routes_owner.py`）、`clients/`（`mac_cli/{config.py,config.example.json,cli.py,client.py}`、`antigravity_cloud/cloud_boot.py`、`tests/test_context_hint.py`）与 `docs/API_CONTRACT.md` 至 DX4600 `/volume2/docker/hakimi/memory/app/`。仅平滑重建 `hakimi-memory` 容器，未改动 `.env`、`compose.yaml`、`/run/secrets`、`llm_router.py`、Hermes/AGY 路由及 `hermes-agent`、`dx4600-tailscale` 等关联容器。同步更新本机 `~/.gemini/config/plugins/memory-keeper/scripts/hakimi_thin/{config.py,client.py}`（保持 `~/.hakimi-memory/config.json` 与 `0600` 权限不变）。

**核心变更**
- **服务端 `850ms` 嵌入预算与护盾后台暖缓存（`config.py`、`routes_owner.py`、`retrieval.py`、`docs/API_CONTRACT.md`）**：`Settings` 新增 `session_context_embed_timeout_ms: int = 850`（范围 `50..5000`，对应 `HAKIMI_SESSION_CONTEXT_EMBED_TIMEOUT_MS`）；`GET /v1/session-context` 将 `query_embed_timeout_ms` 默认值改为缺省读取服务端配置；`HybridRetriever.build_session_context` 改用 `asyncio.create_task` + `asyncio.shield`（强引用追踪于 `_bg_embed_tasks` 并在 done callback 中回收异常），子超时时立即降级 `lexical_fast_fallback` 同时保活在途 Vertex 请求于后台暖热 `_query_cache`，不触发未捕获任务异常告警。
- **Mac 与云端自适应子超时下发（`clients/mac_cli/*`、`clients/antigravity_cloud/cloud_boot.py`）**：`ClientConfig` 新增 `query_embed_timeout_ms`（默认 `850`，范围 `50..5000`，同步更新 `to_safe_dict()`、`config.example.json` 与 `init-config`）；`HakimiMemoryClient.session_start_context` 与 `CloudMemoryClient.cloud_boot` 在 `context_hint` 非空时按剩余截止时间预留 `350ms` 往返余量动态传递 `query_embed_timeout_ms = max(100, min(cfg, int((rem_s - 0.35) * 1000)))`，`context_hint` 为空时省略该参数，保持 Python 3.9 纯标准库兼容。

**验证**　本地 `ruff check .`、`ruff format --check .`（171 files）与 `git diff --check` 全绿；定向 `pytest`（`tests/test_session_focus_and_fast_context.py`、`clients/tests/test_context_hint.py`、`clients/tests/test_ramdisk_routing_and_clients.py`）通过 `27 passed`；Apple `/usr/bin/python3`（3.9.6）`clients/tests/test_context_hint.py` 通过 `10 tests`；本机 `memory-keeper` 插件全套单测通过 `125 tests`（`config.py` / `client.py` SHA-256 完全一致）。DX4600 上线镜像 `hakimi-memory:embed-tune-20261218`（ID `sha256:ca2936b0563725502f3b9132ca1b588d264a8acb5d0b2af8951dc3857e24ea60`），容器状态 `(healthy)`；`config.py`、`retrieval.py`、`api/routes_owner.py` 在本地、NAS `/app/src`、容器 `/app/src` 与 `site-packages/hakimi_memory` 四端 SHA-256 100% 一致；`127.0.0.1:12150/v1/healthz` 与 `127.0.0.1:12151/api/healthz` 均返回 `200 OK`。Mac 经 Tier-2 Mesh（`http://100.64.0.1:12150`）实测 `session_start_context(context_hint="hakimi-memory SessionStart 预召回")`：容器刚重启超冷首调 `1347.9ms`（`tier=mesh (2)`、`offline=false`、`recall_mode=lexical_fast_fallback`，未降级至离线缓存且护盾后台完成暖缓存）；1.2s 后复调命中热缓存 `474.36ms`（复核 `580.12ms`、`tier=mesh (2)`、`offline=false`、`recall_mode=hybrid_semantic`，解码负载含 `"recall_mode": "hybrid_semantic"`、`recalled_facts=4`、`recalled_events=1`）；全新未缓存查询实测 `1324.96ms`（`tier=mesh (2)`、`offline=false`、`recall_mode=lexical_fast_fallback`，稳居 `1.5s` 硬阈值内）。

**回退**　DX4600 回退目录 `/volume2/docker/hakimi/memory/rollbacks/embed-tune-20261218/`（含 `old.id` `42c3c9624bc2`、`new.id` `ca2936b05637`、`src-at-cutover/`、`clients-at-cutover/`、`pyproject.toml.before`、`README.md.before`、`API_CONTRACT.md.before`、`source-before.sha256` 与仅回退代码和镜像、绝不覆盖在线数据库的 `rollback.sh`，旧镜像标为 `hakimi-memory:before-embed-tune-20261218`）；Mac 插件回退目录 `~/.gemini/config/plugin-backups/memory-keeper-before-embed-tune-20261218/`。

## 2026-12-18 00:23 DX4600 上线记忆进化 v2.2 全栈闭环（`100 / 100 HEALTHY`、11 项 MCP 工具、单次 RTT `SessionStart` 与 RamDisk 双轨缓存）

**发布范围**　在 `checkup-hygiene-20261217-2308`（`3277dd1e95dc`）基线上合并 4 条零重叠特性分支并上线至 DX4600（同步 `src/`、`clients/`、`scripts/`、`pyproject.toml`、`README.md`，不改动 `.env`、`compose.yaml` 与 `/run/secrets`）。仅平滑重建 `hakimi-memory` 容器，未触碰 `hermes-agent`（`b141343d5656`）、`dx4600-tailscale`（`88351442611a`）及隧道容器。同步更新本机 `~/.gemini/config/plugins/memory-keeper` 的 `scripts/hakimi_thin/`、`scripts/on_session_start.py` 及 `~/.hakimi-memory/config.json`（保留 `0600` 权限，启用 `"ssh_remote": "DX4600-remote"` 与 `"route_cache_ttl_seconds": 300`）。

**核心能力**
- **单次 RTT `SessionStart`、子超时词面快退与跨端活跃焦点（`retrieval.py`、`routes_owner.py`、`mcp_server.py`）**：`GET /v1/session-context` 支持 `recent_archive_state=all` 单次往返补齐活跃与已归档近期原话（`total_active` 严格保持仅统计活跃轮次），支持 `include_thread_focus=true` 注入跨端活跃会话焦点，并通过 `query_embed_timeout_ms=450` 在查询向量超时时无缝降级至零阻塞 `lexical_fast_fallback`（跳过向量嵌入与点积，保留 CJK FTS5 + 一跳实体图谱 + 时效召回）；新增 `GET /v1/focus` 与 2 项 MCP 工具（`memory_latest_focus`、`memory_entity_timeline`，MCP 工具总数升至 **11 项**）。
- **Workspace V2 语义向量补齐、实体双时态演进时间线与事实分拣箱（`workspace_store.py`、`owner_knowledge.py`、`owner_schema.py`、`scripts/import_triage_candidates.py`）**：保留 Layer 0 `events` 不可变触发器红线；后台与 `POST /v1/admin/backfill`（扩展支持 `zone="workspaces"|"all"`）对历史/离线工作区卡片自动补齐 E1 语义向量（严格 `use_owner_cache=False` 与四段式 AAD）；新增加密 `fact_candidates` 分拣表及导入/筛选/单条或批量审批接口（支持保留指定候选 ID、复用已有 E1 向量或审批时按需嵌入及 `supersede_id` 双时态合流）与 `GET /v1/entities/{entity}/timeline` 双向演进链追溯。
- **双时态矛盾检测与 Inspector V2 探索视图（`diagnostics.py`、`inspector_app.py`、`inspector_ui/*`）**：全景体检新增极性反转与单值属性冲突 `contradictions` 检测（保持 8 项体检 ID 与 `100 / 100` 健康基线不虚警）；Inspector 新增「工作区 V2」「实体演进时间线」「事实分拣箱」三个子视图与多区向量补齐动作，全量 DOM 构造零 `innerHTML` / 零内联事件符合严格 CSP。
- **Mac 四级智能路由、RamDisk 双轨缓存与云端/Hermes 对齐（`clients/*`）**：`router.py` 通过零发包 UDP 本机路由探测（实测 `0.022ms < 0.1ms`）秒跳过异网段失效 LAN 直达 Tier-2 Mesh，并新增 `stdin` 传参零命令行密钥暴露的 `ssh_remote` 兜底；`local_store.py`、`client.py` 与 `mcp_stdio_bridge.py` 接入 `~/.gemini/antigravity/.ramdisk_mnt/hakimi_memory/`（`0700` 目录 / `0600` 文件，按会话快照 `sessions/<cid>.json`、`latest_context.json`、`<2ms` 工作区决策简报 `workspace_brief` 与 11 工具 MCP stdio 桥接 LRU 缓存）；`temp-workspace` 新增高信号决策卡片 V2 `auto-promote`；Hermes `evergreen_projector.py` 新增双时态活跃偏好与关键决策事实投影；云端 `cloud_boot.py` / `cloud_session_start.py` 对齐上下文渲染与 `\u003c`/`\u003e` 安全转义。

**验证**　上线镜像 `hakimi-memory:goal-v22-20261218`（ID 前缀 `42c3c9624bc2`），静态资源版本 `27356e4145d765b9`。切换前触发并校验全部 7 个在线 SQLite 库加密 `VACUUM INTO` 快照（`hakimi_memory_daily_20261218_001634_189961.tar.gz.vault`，SHA-256 `dea58548e2bedfe05c426c4744705f0f1b732576352164efb2b8b8b6104ef426`，已上传 Drive `1gwKbsRSjSV0mJPuglOfzAaLs0-nFQwV3`，隔离解压逐库 `PRAGMA integrity_check` 全 `ok`）。断网只读 UID 10001 容器通过 `18/18` 混合检索基准与全接口冒烟。上线后本机 `src/`、NAS `/app/src`、容器 `/app/src` 与 `site-packages/hakimi_memory` 四端 69 个运行文件 SHA-256 100% 一致；`12150/v1/healthz`、`12151/api/healthz`、`https://memory.boiser-tech.cloud/v1/healthz` 及 `docker exec hermes-agent hermes mcp test hakimi-memory`（**11 工具**）全部通过；`evergreen_projector.py` 已更新 `/volume2/docker/hermes/workspace/HAKIMI_EVERGREEN_DIGEST.md`（含活跃双时态偏好与关键决策段落）；`temp-workspace auto-promote` 已将工作区决策卡片提升至 DX4600 V2，`POST /v1/admin/backfill`（`zone="all"`）返回 `updated=0`，线上全景体检达 **`100 / 100`（`healthy`，`8/8 OK`，`2,709 + 3` 条文档与工作区记录 E1 语义向量覆盖率 `100%`，`contradictions=0`）**。本机 `192.168.31.x` Wi-Fi 下实测 LAN 探测跳过仅 `0.022ms`，`SessionStart` 单次 RTT Mesh 响应无查询 `444.5ms`、带工作区与用户输入预召回 `916.4ms`（稳居 `1.5s` 阈值内，直接渲染 `recalled_facts`、`recalled_events`、`thread_focus`、`workspace_brief` 并落盘 `0700`/`0600` RamDisk 快照）。本地 `ruff`、16 项前端单测、59 项 Apple Python 3.9 客户端单测、125 项 `memory-keeper` 插件单测、616 项 `pytest`（+16 子测试）与 `18/18` 检索基准全绿。

**回退**　DX4600 回退目录 `/volume2/docker/hakimi/memory/rollbacks/goal-v22-20261218/`（含 `old.id` `3277dd1e95dc`、`new.id` `42c3c9624bc2`、`immediate.vault`、`backup.sha256`、`integrity_check.json`、`source-before.sha256`、`release.sha256`、`src-at-cutover/`、`clients-at-cutover/` 与仅回退代码和镜像、绝不覆盖在线数据库的 `rollback.sh`，旧镜像标为 `hakimi-memory:before-goal-v22-20261218`）；Mac 插件回退目录 `~/.gemini/config/plugin-backups/memory-keeper-before-20261218/`。

## 2026-12-17 23:15 DX4600 上线记忆体检校准增强与历史重复事实双时态治理（`100 / 100 HEALTHY`）

**发布范围**　在 `mem-evolve-20261217-2230`（`2521dd3b487e`）基础上更新 2 个运行文件（`src/hakimi_memory/diagnostics.py`、`src/hakimi_memory/inspector_ui/views_overview_checkup.js`）及单测 `tests/test_diagnostics_workspaces_zone1.py`，并在切换后对线上 16 条历史重复/过时事实执行双时态 `supersede_fact` 无损合流（`layer0_untouched=true`，100% 合并保留原话证据 ID）。

**核心变更**
- **体检 `archive_backlog` 对齐逻辑轮次口径**：停用 `episodes` 时按 `_active_turn_ids` 统计未归档逻辑轮次（同轮多条进度修订不重复计入触发阈值），并在 `metrics` 同时输出 `logical_active_turns` 与 `events_active`，消除未满 40 逻辑轮次时的误报扣分。
- **体检 `duplicate_facts` 消除版本/PR/同批切面误报并修复新旧方向**：非精确重复对存在互斥版本号（如 `2.40.0` vs `2.40.1`/`2.41.1`）、互斥 `#PR/Issue` 编号（如 `#2067` vs `#1757`）或同次 `events:raw_*` 抽取的互补不同主题切面时不再误判重复；非精确重复对间隔 ≥5 分钟时按时间保留较新事实为 `canonical`（全序一致，防旧状态反向覆盖新进展）；Inspector 预览合并弹窗新增「`⇄ 交换保留方向`」按钮。
- **线上历史重复事实双时态治理**：将 3 条局部 MacBook Air 硬件片段合流为完整主事实 `om_f49e503b08604d4496a5`（含 E1 语义向量与全部 5 条原话证据），并对 6 条重复的 Hermes 路由偏好、2 条早期进度拆分的 `decision 1 -> 2`、2 条 OpenClaw/Hermes 接入重复、1 条月额度耗尽重复及 2 条已过时的 384MB/CLI 未接入内存盘旧状态共 **16 条**记录执行 `supersede_fact(dry_run=False)`，随后重新导出上传 8 份可读 Markdown 至 Google Drive。

**验证与回退**　上线镜像 `hakimi-memory:checkup-hygiene-20261217-2308`（ID 前缀 `3277dd1e95dc`），静态资源版本 `9096b9b560670c58`。三端 69 个运行文件 SHA-256 100% 一致；代码上线后、数据去重前体检先由 `80` 升至 `85`（6 对误报与积压误报消除，仅余 15 对真实重复），完成 16 条双时态合流后全景体检达 **`100 / 100`（`healthy`，`8/8 OK`，`total_issues=0`，`2,687 + 2` 条文档语义向量覆盖率 `100%`）**。本地 `ruff`、16 项前端单测与 35 项体检/校准 Python 单测全绿。回退目录 `/volume2/docker/hakimi/memory/rollbacks/checkup-hygiene-20261217-2308/`（含去重前加密快照 `pre-dedup.vault`、`backup.sha256`、`dedup_report.json`、`old.id` `2521dd3b487e` 与 `rollback.sh`）。

## 2026-12-17 22:45 DX4600 上线双时态事实演进、可读事实导出、自适应检索、Workspace 体检与本机 `SessionStart` 预召回

**发布范围**　将 DX4600 运行镜像对齐至 `main` 分支 `7a31965`（全量 69 个运行文件中 60 个保持不变，更新 9 个文件：`api/{mcp_server,routes_owner,schemas}.py`、`diagnostics.py`、`exporter.py`、`inspector_ui/views_overview_checkup.js`、`pipeline/fact_extractor.py`、`retrieval.py`、`storage/archive_plan.py`）。仅重建 `hakimi-memory` 容器，不触碰 `hermes-agent`、`dx4600-tailscale` 及数据库结构。同步将本机 `~/.gemini/config/plugins/memory-keeper` 的 `scripts/hakimi_thin/{client,local_store}.py` 对齐至 `clients/mac_cli`，并在 `on_session_start.py` 接通工作区项目名 + 首句输入的 `context_hint` 预召回及 `~/.local/bin/hakimi-mem` 软链。

**核心能力**
- **可读双时态事实导出（`exporter.py`）**：在停用情景归档（`HAKIMI_CONVERSATION_SUMMARY_TURNS=0`）下自动导出按分类聚合的 `facts/active_facts.md` 与按月演进档案 `facts/YYYY-MM.md`（标注 `[ACTIVE]` / `[SUPERSEDED]`，保持 `Antigravity_Memory` 旧目录冻结红线）。上线后已立即向 `Antigravity_Memory_Export/facts/` 导出并上传 `active_facts.md`（284.6 KB）、`2026-12.md`（274.8 KB）与 `2026-11.md`（47.6 KB）。
- **双时态事实保守对齐与迟到回复消费（`fact_extractor.py`、`archive_plan.py`）**：抽取前按词项与实体注入至多 24 条脱敏既有活跃事实参考，落库前经本地三级保守核验解析 `supersede_id`；归档规划在阈值判断前原子消费已归档轮次的迟到旧回复。
- **跨 `invalidate()` 增量原话缓存与自适应原话补查（`retrieval.py`、`mcp_server.py`）**：Layer 0 原话解密与内存 FTS 种子跨 `fact`/`notebook` 更新复用；MCP `memory_recall` 默认开启零额外 Embedding 的 `adaptive_events_fallback`。
- **`Workspace V2` 与 `Zone 1` 纳入体检与总览（`diagnostics.py`、`views_overview_checkup.js`）**：总览与 8 项体检覆盖 `workspaces/*.sqlite3` 字节统计、`quick_check`、权限/Fernet 校验与 E1 向量覆盖率（`2/2 = 100%`），并纳入 `zone1_failed_slices` / `zone1_pending_slices`（当前均为 `0`）。
- **Mac `SessionStart` 全链路 `context_hint`**：线上透传 `GET /v1/session-context?query=...`，1.5s 超时或断网自动回退 `~/.hakimi-memory/cache.sqlite3`（已刷新 50 条热事实 + 50 条热原话）本地词面与 CJK 双字组召回。

**验证**　上线镜像 `hakimi-memory:mem-evolve-20261217-2230`（ID 前缀 `2521dd3b487e`），静态资源版本 `b985cd0d49aab7ee`。切换前完成 7 库 `VACUUM INTO` 加密备份并通过 `PRAGMA integrity_check` 及 Drive 上传（`hakimi_memory_daily_20261217_223216_238317.tar.gz.vault`，`verified=true`）。断网只读 UID 10001 容器通过 18/18 混合检索基准与 5 项新特性冒烟校验。上线后 NAS `/app/src`、容器 `/app/src` 与 `site-packages/hakimi_memory` 三端 69 个运行文件 SHA-256 100% 一致；`12150/v1/healthz`、`12151/api/healthz` 与 `hermes-agent` MCP 9 工具探测全绿；全库 2,699 条文档 + 2 条工作区记录语义向量覆盖率 `1.0`；Mac Apple Python 3.9 下插件单测与 `test_context_hint.py` 全绿，实测线上 Tier-2 Mesh 与离线 Tier-4 均能按工作区提示召回目标项目事实与原话。

**回退**　DX4600 回退目录 `/volume2/docker/hakimi/memory/rollbacks/mem-evolve-20261217-2230/`（含 `old.id` `94cd285621a4`、`new.id` `2521dd3b487e`、`immediate.vault`、`backup.sha256`、`source-before.sha256`、`release.sha256`、`src-at-cutover/` 与 `rollback.sh`，旧镜像标为 `hakimi-memory:before-mem-evolve-20261217-2230`）；Mac 插件回退目录 `~/.gemini/config/plugin-backups/memory-keeper-before-20261217-2244/`。

## 2026-12-17 14:24 DX4600 上线 Zone 1 `agy_then_vertex` 与流式 Vertex `gemini-4-neon (XHIGH)`

**发布范围**　在 `zone1-align-20261217`（`caaffc94e3c4`）基础上仅更新 2 个运行文件（`src/hakimi_memory/config.py`、`src/hakimi_memory/pipeline/llm_router.py`），**未带入本地未提交的 `storage/archive_plan.py` 改动**。仅重建 `hakimi-memory` 容器，不触碰其余容器及数据库结构。

**核心变更**
- **Zone 1 支持 `agy_cli` 复用与组合策略**：新增 `HAKIMI_SESSION_LLM_FALLBACK`（`vertex` | `agy_cli` | `vertex_then_agy` | `agy_then_vertex`，默认 `vertex`）。DX4600 配置为 `agy_then_vertex`：在隔离 Hermes 熔断时优先通过脱敏后的 Mac `agy_cli`（`gemini-4-neon-xhigh`，`toolPermission="strict"` + `MEMORY_KEEPER_ARCHIVE_WORKER=1`，无工具无记忆，零 Vertex 计费）补压；当 Mac 离线、排队超时或出错时自动无缝切回 Vertex。
- **Vertex 升级 `gemini-4-neon` + `XHIGH` 流式调用**：新增 `HAKIMI_LLM_FALLBACK_THINKING_LEVEL`（默认 `LOW`，DX4600 设为 `XHIGH` 并自动放宽 `max_output_tokens=65536`）与 `HAKIMI_LLM_FALLBACK_TIMEOUT_SECONDS`（默认 `180`，DX4600 设为 `300`）。`VertexGeminiProvider.generate_json()` 升级为流式 `generate_content_stream`（跳过 thought-only 分片并在退出时 `aclose()`，同时兼容仅实现 unary 的单测 mock），根治了 `gemini-4-neon (XHIGH)` 深度思考触发 unary `:generateContent` 180s `504 Gateway Timeout` 的问题。

**验证与补压结果**　上线镜像 `hakimi-memory:zone1-neon-stream-20261217`（ID 前缀 `94cd285621a4`，过渡镜像 `zone1-neon-agy-20261217` `33790c6af81c`）。NAS 源码、容器 `/app/src` 与 `site-packages/hakimi_memory` 三端全部 52 个 `.py` 文件 `LC_ALL=C` SHA-256 逐一匹配；`12150/v1/healthz` 与 `12151/api/healthz` 均返回 `200 ok`；离线 UID 10001 冒烟与零写库流式 Vertex 实测探针均通过（`VERTEX_STREAM_PROBE_OK 6.41s`）。生产双路径均已实战验证：Mac `agy_cli` 成功 8 次，期间 1 次排队超时（`agy_timeout`）自动切至 `gemini-4-neon:streamGenerateContent?alt=sse` 返回 `HTTP/1.1 200 OK`（零 `504`）。`POST /v1/admin/backfill`（`zone="sessions"`）返回 `updated=0`（100% E1 语义向量）。两个 QQ 群历史故障切片已全部恢复为 `failed=0 / unconfirmed=0`：`group:…1013`（`0f19e746256a6d43`）达 `done=366, covered=6, profiles=11, chronicles=222`（仅剩 3 在途 + 1 待压由后台循环收尾）；`group:…2452`（`b2f8b93720fc6a5f`）达 `done=387, covered=9, profiles=7, chronicles=56`（仅剩最后 9 片后台循环收尾）。本地 `ruff` 与 74 项定向单测全绿。

**回退**　回退目录 `/volume2/docker/hakimi/memory/rollbacks/zone1-neon-stream-20261217/`，含 `prev-image-id.txt`（`33790c6af81c`）、`env-before.bak`、`llm_router.py.before` 与 `release.sha256`（前序快照 `/volume2/docker/hakimi/memory/rollbacks/zone1-neon-agy-20261217/` 与 `zone1-align-20261217/` 均保留）。

## 2026-12-17 13:55 DX4600 上线 Zone 1 群聊记忆方案一对齐加固

**发布范围**　严格基于 Codex 13:32 上线的话题星图基线镜像 `hakimi-memory:topics-20261217-1255`（`4b19fd4045a8`，核验 `rollbacks/topics-20261217-1255/release.sha256`），仅覆盖 8 个 Zone 1 运行文件（`app.py`、`config.py`、`api/schemas.py`、`api/routes_sessions.py`、`api/routes_admin.py`、`storage/session_store.py`、`pipeline/session_compressor.py`、`pipeline/workers.py`），**未带入本地 `storage/archive_plan.py`**。仅重建 `hakimi-memory` 容器，不触碰其余容器及数据库结构；配套 `hakimi-surf`（提交 `c6ac24259055`）已完成 `hakimi-bot` 热更（`11ab78c2492b`），透传 `raw_recall` 并对齐冷切片默认保留策略。

**核心能力**
- **Zone 1 检索与原话兜底**：每会话按 `(db_fingerprint, epoch, version, slice_count)` 懒加载 `:memory:` CJK FTS5 + `float16` NumPy 快照（零明文落盘，最多缓存 16 个会话）；`prefetch(recall=true)` 新增 `raw_recall`（默认 2 槽，支持 `raw_limit`），从 `cold_history_slices` 捞取脱敏原话摘录；`prune()` 默认保留冷切片（`HAKIMI_SESSION_COLD_SLICE_RETENTION_DAYS=0`）。
- **压缩器加固与后台自愈**：按 `60 条 / 18 KB` 控批 + `40 条 / 12 KB` 分块并带 3 条只读 `previous_context`；送模前与入库前双向密钥脱敏；注入活跃成员 `known_profiles` 防覆写；按会话加 `asyncio.Lock` 防并发 `compression_stale`；瞬态 `LLMProviderError` 指数退避重排（默认 3 次）并由 `BackgroundSupervisor._session_compress_loop` 自动补压；修复 `PUT /{scope}/entries` 编辑编年史时向量退化与 `POST /v1/admin/backfill` 跳过 `sessions` 的问题。

**验证与历史切片补提**　最终镜像 `hakimi-memory:zone1-align-20261217`，镜像 ID 前缀 `caaffc94e3c4`。切换前完成 7 库加密备份并上传 Drive（`hakimi_memory_daily_20261217_134536_508939.tar.gz.vault`，`verified=true`）。离线只读容器冒烟验证通过；NAS 源码、容器 `/app/src` 与 `site-packages/hakimi_memory` 三端 69 个运行文件 SHA-256 一致；`12150/v1/healthz`、`12151/api/healthz` 与 `hakimi-bot` `12141/healthz` 均返回 `ok`；跨区 `session` Token 调 `/v1/recall` 返回 `403`；`/v1/admin/backfill`（`zone="sessions"`）返回 `updated=0`（100% 语义向量）。两个 QQ 群历史失败/待确认切片已全部重排入队并由新分块器与后台循环持续补压（`group:…1013` 条目 `174→191`，`group:…2452` 条目 `41→44` 且剩余 73 片后台静默消化中，两群 `failed=0`、`unconfirmed=0`）。本地测试 `hakimi-memory` 47 项 + `hakimi-surf` 54 项及 `ruff` 全绿。

**回退**　回退目录 `/volume2/docker/hakimi/memory/rollbacks/zone1-align-20261217/`，含 `old.id`（`4b19fd4045a8`）、`new.id`（`caaffc94e3c4`）、`source-before.sha256`、`release.sha256`、`src-at-cutover/` 与 `rollback.sh`（只回退代码与镜像，不覆盖在线数据库）；旧镜像标为 `hakimi-memory:before-zone1-align-20261217`。

## 2026-12-17 13:32 DX4600 上线话题星图

初次打开默认用星轨。搜索框下点「话题」，也可以直接打开[话题星图](http://100.64.0.1:12151/?layout=topics#/)或[星轨](http://100.64.0.1:12151/?layout=orbit#/)。[分组算法和对照结果](TOPIC_MAP_TRIAL.md) · [接口](API_CONTRACT.md#optional-topic-layout)。分组来自私人区已有的有效事实向量。原话可以跨话题，群聊单列，缺少依据时归入「未归类」。分类和名称只用于浏览。

**发布范围**　基于实际在运行的工作区 V2 镜像 `8b140696868a`，只更新 10 个星图运行文件，含会话节点按窗口内最早可见回复确定起点的修正。`storage/archive_plan.py` 的本地修正未包含。仅替换 `hakimi-memory` 容器。工作区 V2 的 1 个工作区、私人 AGY 按需备用、群聊 Vertex 备用、向量模型、配置和 4 个关联容器保持原样。没有迁移、重新抽取或导入数据。

**验证**　镜像 `hakimi-memory:topics-20261217-1255`，镜像 ID 前缀 `4b19fd4045a8`，静态资源版本 `0ba8d9674ce84595`。NAS 源码、容器源码和安装包的 69 个运行文件逐一匹配。切换前后 7 个数据库均通过加密备份校验和 SQLite 检查，58 张业务表行内容完全相同，含 2,175 条原话、384 条事实和 640 条事实引用。发布时两种布局均为 3,199 节点、3,682 条关系，普通视图隐藏 17 条体检专用提示。10 个私人话题，8 个私人节点未归类，4 个群聊会话单列。后续增量会改变数值。

本地全量 Python 回归通过 543 项和 16 个子测试，前端通过 16 项。另用实际发布源码跑过 62 项星图、会话和权限等专项测试。独立 Edge 会话访问正式地址，普通刷新匹配 16 个静态资源，验证了触屏宽度、横竖屏切换、按话题展开、跨话题引用、时间轴、体检和多回复定位。没有找到已打开的 12151 标签页。通过外网组网访问健康接口时观察到约 4.4 秒中断。

本次交付的正式页面截图为 `topic-map-dx4600.png`、`topic-map-dx4600-links.png`、`topic-map-dx4600-mobile.png` 和 `topic-map-dx4600-light.png`。截图含私人话题名，仅保存在本机，未放入仓库。窄屏图使用 Edge 的 393 × 852 视口。浅色复测时正式库已新增一条原话，截图数字相应变化。

**回退**　通过 `ssh DX4600-remote` 进入 NAS，回退目录为 `/volume2/docker/hakimi/memory/rollbacks/topics-20261217-1255`。目录内 `release.sha256` 是发布清单，`source-before.sha256` 是原版清单，`delta` 列出改动文件。`immediate.vault` 和 `after.vault` 是切换前后加密备份。需要退回上个程序版本时先检查是否已有后续发布，按 `backup.sha256` 和 `release-files.sha256` 复核，再执行该目录的 `bash rollback.sh`。脚本校验运行镜像和部署配置，切回上版应用与镜像，保留在线数据库。切勿用旧快照覆盖之后的新写入。

## 2026-12-17 12:11 工作区协作改用精简卡片和路径租约

已停用并移除本机 Codex 的全量对话同步服务、登录启动项、安装包、进度文件、源码和专用测试。Antigravity 侧也已移除自动同步入口。共享的 [Workspace Bus](../clients/workspace_bus/README.md) 和 DX4600 V2 工作区服务继续使用。

按[仓库协作说明](../README.md#codex-与-antigravity-中的-gemini-如何协作)执行。用 `temp-workspace brief` 查看交接和租约，明确认领修改路径，完成后发精简卡片并释放租约。只按需保存长期项目决策，不自动上传聊天原文。

## 2026-12-17 00:45 私人区备用生成改用按需 AGY

外网用 `ssh DX4600-remote`。本次运行镜像为 `hakimi-memory:agy-private-20261217-0013`，ID 前缀 `83765c6c320e`，静态资源版本 `4c68ca445df83985`。本次只发布私人区备用生成、对应状态显示和组网转发。后续工作区协作开发独立进行。正式包以回退目录的 `package.sha256` 为准。

私人 Hermes 失败后由 DX4600 发起一次双向证书验证，按需调用 Mac 的 `gemini-4-neon-xhigh`。群聊继续使用隔离 Hermes 和 Vertex `gemini-4-hydrogen`，向量仍为 `gemini-embedding-001`。详见[配对、验证和回退](../clients/agy_cli/README.md)。重建容器时保留现有 `compose.tailscale.yaml` 的启动命令和只读转发目录，保留 `/run/secrets/agy-mac`。不要在镜像里打包证书私钥。

切换前后均验证了 6 个数据库的加密备份。同一份备份在新旧镜像中的 197 个会话、轮次顺序和旧回复关系摘要一致。模拟主路由失败和 Mac 离线后，原话仍待处理。恢复后真实 AGY 返回一条带原话引用的事实。正式容器另用独立路由实例核对了一次虚构输入，无正式写入。Edge 在普通刷新后加载了 14 个匹配的静态文件，确认总览两条备用路由和旧回复切换。未重跑历史事实。

DX4600 回退目录为 `/volume2/docker/hakimi/memory/rollbacks/agy-private-20261217-0013/`，Mac 回退目录为 `~/.hakimi-memory/agy-fallback/rollback-20261217-0013/`。检查是否有更新的部署后再决定回退。切勿用旧快照覆盖后续新记忆。

### 这次发布之后的本地改动

按 Antigravity 的两条复核意见，`diagnostics.py` 把会话可见时间提前到窗口内最早保存的回复。`storage/archive_plan.py` 在检查归档阈值前识别已归档回复的迟到版本，只处理已证实的单一路径，提交时再核对一次。合成样例中 4 项回归测试均从失败转为通过。发布前快照中这两类受影响记录均为 0。13:32 仅前一项随星图上线。

[话题星图试验](TOPIC_MAP_TRIAL.md)在同一份隔离快照上比较了 4 种分组方式。当时只做了隔离试验。13:32 新增了可切换的话题视图，保留原有引用和对话链。

## 2026-12-16 23:46 原话会话归组与备份核对

**当时部署**　外网用 `ssh DX4600-remote`。镜像 `hakimi-memory:agy-turns-20261216-2303`，ID 前缀 `8d474abe0c2d`，静态资源版本 `f72bc5579a6e6d73`。以回退目录中的 `package.sha256` 为运行文件清单。63 个文件在 NAS 源码、容器源码和安装包中逐一一致。只切换记忆服务，Hermes 容器与模型路由不变。继续停用持久情景摘要。

**星图与检索**　[会话识别规则](AGY_CONTEXT.md#原话如何连接)将同一输入下有完整修订链的 AGY Stop 回复归到同一轮。旧回复保持原 ID 和独立证据关系。在星图打开「对话链 → 原话会话」，展开带回复数量的轮次即可切换版本。回归样本 16 条回复分属 4 轮，按用户步骤排列为 0、198、218、320，各有 6、2、7、1 条。无明确关系的重复步骤继续分开。批处理、原话窗口、检索前后文和会话回顾都按轮处理。离线历史审计仍逐条覆盖全部原话。

**历史数据**　只用 DX4600 上 12 月 9 日、13 日的两个 AGY 备份包，[恢复流程](AGY_CONTEXT.md#从旧版-agy-备份补回会话位置)新增 106 条加密位置，含 13 条主会话逐字稿、77 条独立备份片段和 16 条仅可验证存档顺序的来源键。后两类分别标出片段边界和存档顺序。独立片段之间不能按步骤接续。剩余 85 条原话单独保留，内含 11 月 12 日的 52 条。没有把历史事实候选写入正式库。

**验证与回退**　切换时共 2,117 条原话，原话会话由 195 个增至 199 个。新增 106 条绑定的事务前后，除 `agy_origins` 外其余 17 张所有者表的内容哈希均未变化。正式接口逐条复核了上述 122 条原话、窗口与证据哈希。独立 Edge 桌面、390 像素窄屏、普通刷新、14 个资源和回复切换验证通过。原有 Edge 标签页已刷新，浏览器禁止从 AppleScript 读取页面内容。核验时服务端和客户端共 400 项测试及 16 个子测试、前端 11 项、混合检索 18 项通过。

回退目录为 `/volume2/docker/hakimi/memory/rollbacks/agy-turns-20261216-2303/`。切换前后验证过 6 个数据库的加密快照。需要回退时先核实当前镜像与 `new.id` 一致并检查是否已有后续发布。`rollback.sh` 按原加密计划精确撤回新增绑定并恢复旧源码和镜像，保留后来写入的对话。不要直接覆盖正在接收新数据的数据库。

## 2026-12-16 19:37 停用情景归档

**Codex 留给 Gemini**　2026-12-16 19:37（上海时间）DX4600 已[停用情景归档](RAW_HISTORY.md#停用情景归档)。通过 `ssh DX4600-remote` 连接。运行镜像 `hakimi-memory:raw-only-20261216-1908`，ID 前缀 `e07a43402606`，对应提交 `f5ce2ad`。该提交的 63 个运行文件与 NAS、容器源码及实际安装包逐一相同。独立检出验证通过 Python 370 项及 16 个子测试、前端 9 项。后续格式化仅给 `retrieval.py` 增加一个空行，无需重启服务。只重建了记忆容器。保留 `HAKIMI_RECALL_EVENT_SLOTS=1`，将 `HAKIMI_CONVERSATION_SUMMARY_TURNS` 设为 0。新原话继续抽取事实，强制处理也不会保存摘要。用户需要时用 `memory_review_conversation` 临时回顾。

**迁移与验证**　19:37 的正式库有 2,100 轮原话、315 条事实和 384 个实体。旧归档和成员关系均为 0，111 条历史事实改用 `events:legacy_…` 标记，原话证据全部保留。断网副本以相同原话逐题比较 443 个样例，未发现可追溯性下降。正式接口复测 269 题，改写题 111 / 114 可追溯。星图有 189 个原话会话、3,012 个节点和 3,202 条边。原标签页已刷新，另用 Edge 桌面与窄屏验证「原话会话」和 13 个静态资源，版本 `1706941fe2239fde`。原来基于归档数量判断处理进度的检查，改为查看原话状态和事实的直接引用。

**回退**　使用 `/volume2/docker/hakimi/memory/rollbacks/raw-only-20261216-1908/` 中的代码和[加密迁移计划](RAW_HISTORY.md#迁移与局部撤回)。在断网副本验证了局部撤回和重复执行。回退脚本只负责代码、配置和镜像。历史发布及实验见下文，时间和数量仅代表各次核验时点。

**22:00 正式库快照**　新收 5 轮对话，后台处理 7 轮并新增 6 条直接引用证据的事实。2,105 轮原话、321 条事实（319 条有效）、389 个实体、190 个原话会话，情景归档和归档成员均为 0。重新检查的 445 个样例中，改写题前五项可追溯率由同一快照还原旧归档时的 108 / 114 提高到 110 / 114。默认前八项为 112 / 114，保留结果再补查原话前十能覆盖 114 / 114。查看[复测细节](RAW_HISTORY.md#检索对照)。

**22:24 历史候选复核**　首轮补写的 62 条仍在正式库。剩余 [1,194 条候选](RAW_HISTORY.md#其余候选事实的逐条复核)已由本机 AGY 完成逐条评审，最高并发 20。380 批有效回执通过独立重算，缺失 0 批。本次没有追加 Vertex 批量推理。797 条通过证据、归属、全部名称和长期价值检查，对照正式快照后保留 612 条，暂缓 582 条。该批次没有正式写入。

**留给 Gemini**　先查[断网副本对照](RAW_HISTORY.md#把通过的候选放进临时副本会怎样)。一次加入 612 条会让改写题的默认前八项事实直引从 28 增至 53，但可追溯题数从 112 降到 108。多预留一个原话位置仅恢复到 110。只加 25 条偏好时前八仍为 112，前五少 1 题。保持线上配置及事实不变。后续可优先测试证据不足时用相同条件补查 `layers=["events"], top_k=10` 并按原话 ID 合并。只读复核工具不产生可写入正式库的计划。实验目录的 `SCREEN_VERIFIED.sha256` 和 `supplement/VERIFIED.sha256` 可校验汇总与加密回执。

## 18:47 的检索和补写版本

2026-12-16 18:47（上海时间）在 DX4600 上线[混合检索原话预留和历史补写](RAW_HISTORY.md#正式上线与分批补写)。镜像 `hakimi-memory:event-slots-20261216-1825`，ID 前缀 `1746034b7c91`。只重建了记忆服务，Hermes 实例保持不变。应用包、容器源码和 NAS 工作目录的 63 个运行文件与提交内容一致。保留[原话会话和抽取](#原话会话直接检索和事实抽取)、[不限规模的星图](#不限规模的星图)和 [Zone 2 实体抽取](../src/hakimi_memory/entities.py)。

**12 月 16 日原话回放**　[完整实验](RAW_HISTORY.md)覆盖快照 2,069 轮、575 段。只从 3,409 条提议里追加了通过检查的 62 条。18:50 正式库有 2,095 轮原话、102 份归档、312 条事实和 383 个实体。原有 250 条事实及其关联保持一致，未改写原话和归档。未用现有回放结果覆盖正式库。线上 `HAKIMI_RECALL_EVENT_SLOTS=1`，269 组查询通过正式接口复测。关掉预留时将该变量设为 0，再只重建记忆容器。

**12 月 15 日摘要实验**　[历史实体重建](ENTITY_REBUILD.md) 已对 11:39 快照中的 2,056 轮原话完整回放。全量重建得到 994 个实体，保守补充版 707 个，原快照 260 个。全量重建的第一条 BOISER 关联排第 241，旧版默认窗口没有显示。新版不限量时三份副本分别显示 28、18 和 18 条 BOISER 关联。两个实验版本均未合并或上线。

**回退与后续核对**　外网用 `ssh DX4600-remote`。18:47 版本的回退目录为 `/volume2/docker/hakimi/memory/rollbacks/event-slots-20261216-1825/`。以 `deployed.id` 核对最终上线镜像，`new.id` 对应早期候选。目录内有已验证的上线前、补写前后 6 库加密备份、旧镜像和源码、`rollback-code.sh`、加密计划与逐批检查结果。回退代码前先核查后续版本和配置变更。撤回数据按[逐批说明](RAW_HISTORY.md#再次补写和撤回)从第 4 批逆序处理，避免整库回退覆盖新对话。后续优先复查数字不符的 6 条及 1 条冲突，在独立问法上检查回答质量。继续使用已保存向量，批量评审按用户成本偏好使用本机 AGY。

## 原话会话、直接检索和事实抽取

2026-12-16 01:00:58 至 01:01:12（上海时间）经 `DX4600-remote` 仅重建 `hakimi-memory`。沿用原有 SQLite、向量模型、鉴权、挂载和 IPv4 绑定。没有改动数据库结构或重启 Hermes。正式运行环境的已安装包、容器源码和 NAS 工作目录与本地 63 个应用文件一致，19 个更新，4 个新增。星图资源版本为 `6d5cd8d8f8137b34`。

**从哪里看**　星图打开「对话链 → 原话会话」。检索原话时用 `memory_recall`，再用 `memory_read_conversation` 展开上下文。明确需要整场回顾时才用 `memory_review_conversation`。见[原话分段与抽取](AGY_CONTEXT.md#按会话归档)、[接口](API_CONTRACT.md#reading-original-turns)和[前端数据](API_CONTRACT.md#original-conversation-paths)。新增文件为 [会话识别](../src/hakimi_memory/storage/conversations.py)、[原话分段](../src/hakimi_memory/pipeline/raw_dialogue.py)、[会话回顾](../src/hakimi_memory/pipeline/review.py)与[星图阅读器](../src/hakimi_memory/inspector_ui/conversations.js)。

| 核查范围 | 结果 |
| --- | --- |
| 切换前后 | 两个健康端点均返回 200。原话密文和向量、状态与批次、加密来源、事实、旧归档、证据与实体关联校验一致。原有 102 份归档、223 条事实、260 个实体、427 条事实与实体关系及其中 18 条 BOISER 关联保留 |
| 正式星图 | 切换时 2,067 轮原话中 1,876 轮归入 183 个会话，其余 191 轮单独可查。新增 1,576 条 `next_turn` 和 300 条 `conversation_start`，117 处不确定边界保持断开。节点从 2,676 增至 2,859，普通连线从 3,070 增至 4,946。原有 149 条跨归档线和 27 条短句跟进仍可见 |
| 正式浏览器 | 私网独立 Edge 普通刷新，1,440 和 390 像素视口均能阅读最长 212 轮的会话。第二页展开的原话与原话接口逐字一致。期间自然新增 1 轮，复查为 2,068 轮和 1,577 条相邻连线。未操作用户已有标签页 |
| 正式检索 | 在 Hermes 容器执行 `hermes mcp test hakimi-memory` 发现 9 个工具，包括两个新工具。REST 和 MCP 同一锚点的 3 轮完整原话一致，时间过滤通过。用已有向量查回了历史已归档原话。核查时 2,040 轮已处理，28 轮活跃，未达到 40 轮自动处理阈值 |
| 后续写入 | 01:10 复查共 2,069 轮，1,878 轮归入 183 个会话，191 轮独立保留。两次新增的用户步骤和时间相同，答复步骤不同。第二份答复到达后，系统撤销一条不确定的相邻关系，共 1,576 条相邻连线、302 条片段起点连线。两个版本的原话均保留。已用合成数据复测星图、检索快照更新和批次选择 |
| 权限 | 正式服务使用不存在的锚点核对读取和整场回顾的访问控制，并核对 MCP 工具列表。`world` 和 `session` 均返回 403，未认证请求均返回 401。没有发起真实会话的模型回顾 |
| 断网回放 | 加密副本检查 2,067 轮的原话链与可读窗口。另用模拟模型回应回放全部分组，每轮处理一次，共 522 批，含 191 个未归属的单轮批次。31 批附带前文。共模拟 573 次分段抽取与 24 次摘要请求，生成 4 份连续 60 轮的摘要。原始密文校验和、完整性和外键检查通过。没有把历史问答再发给模型 |
| 隔离模型验证 | 空白临时库和合成问答通过 Hermes 的 `gemini-4-neon` 路由测试。新一轮使用“第二个方案”和日期，得到的 2 条事实正确引用此前方案与当前轮，均关联目标展厅，没有混入旧摘要中的另一场对话。单次抽取无需摘要，另行请求一次整场回顾未写库。两次调用都没有回退。单例无法代表全部真实会话 |
| 回归 | 302 项 Python 测试与 16 个子测试、9 项前端测试、18 个混合检索基准样例通过。Ruff、JS 语法和 Git 差异检查通过。新增[原话测试](../tests/test_raw_conversations.py)和[星图测试](../tests/conversations.test.mjs) |

**回查指标的含义**　对 107 条已有事实，复用各自的文档向量回查引用的历史 AGY 原话。仅看第一条结果可见对应原话的有 89 条，计入该结果前后各两轮后有 92 条。前五结果分别为 103 和 104 条。这里衡量的是上下文让多少原话可见，不能当作自然语言提问的命中率或排序改善。

### 原话版本的备份与回退

备份目录为 `/volume2/docker/hakimi/memory/rollbacks/raw-conversations-20261216-003815/`。包含 `app-before.tar.gz`、`image.tar`、`databases.tar`、`SHA256SUMS` 和文件清单。6 个在线 SQLite 快照均通过完整性检查，分别对私有区原话、归档、事实，公共区和 4 个独立会话抽样解密。密钥另行保管。隔离材料在同级项目的 `experiments/raw-conversations-20261216-003815/`。避免将私有数据、密钥、日志或实验副本提交到 Git。

如需仅撤销这次应用发布，先确认仍在此版本、校验备份、避开正在抽取或回顾的任务，并保存最新代码和数据。恢复 `app-before.tar.gz` 内 `before.sha256` 列出的 19 个应用文件，移出 `after.sha256` 新增的上述 4 个文件，用 `oldpackage.sha256` 复核旧包。将 `hakimi-memory:before-raw-conversations-20261216-003815` 标为 `hakimi-memory:latest`，在 `/volume2/docker/hakimi/memory/app` 运行以下命令。

```bash
docker compose up -d -t 90 --no-deps --no-build --pull never --wait --wait-timeout 120 hakimi-memory
```

随后复核两个端口、安装包和浏览器资源。保留当前数据卷，数据库快照用于灾难恢复。旧代码识别已处理状态，但不会给新版本已处理的 `raw_*` 批次自动补摘要。

## 会话链和分会话归档

2026-12-16 00:12:30 至 00:12:43（上海时间）只重建记忆服务，Hermes 容器、数据卷、IPv4 端口、模型和鉴权配置保持原样。使用 SSH 别名 `DX4600-remote`。服务目录为 `/volume2/docker/hakimi/memory/app`，实际安装包、容器内源码和 NAS 工作目录均核对了 59 个文件，11 个文件更新，3 个文件新增。用法见[归档说明](AGY_CONTEXT.md#按会话归档)，字段见[接口约定](API_CONTRACT.md#episode-conversation-paths)。

| 核查范围 | 结果 |
| --- | --- |
| 正式星图 | 2,675 个节点，3,070 条普通连线。2,066 轮原话中 2,040 轮已归档，26 轮活跃。102 份归档中 99 份能沿会话连到其他归档。原有 223 条事实、260 个实体、427 条事实与实体关联、18 条 BOISER 关联和 27 条短句跟进均保留 |
| 已归档原话 | 1,849 轮可识别为 183 个会话，191 轮无可靠会话标识。67 个跨归档会话含 1,521 轮，最长跨 20 份归档。混合旧归档仍按原始证据展示 |
| 归档连线 | 共连接 136 对归档。84 对有实线，65 对有虚线，其中 13 对因共享多个会话同时有两类关系。合计 149 条线。星图按需计算连线，未改写已有原话、归档、证据、事实、实体关联或加密来源 |
| 隔离演练 | 断网副本重放快照内 2,060 轮的分组和写入，每轮只分配一次，已知会话没有混写。强制遍历得到 421 批，含 191 个单轮未归属旧记录，29 批带入前段摘录。用合成回应演练归档后中断和继续抽取，全程没有将历史原话再发给模型 |
| 浏览器 | 独立 Edge 在 1,440 和 390 像素宽度经私网访问正式服务，普通刷新后版本为 `501157b8683bcbf2`，可切换长会话并展开原话，显示内容与原话接口一致。没有操作用户原有标签页。合成数据另测同一对归档的多个会话、回溯、窄窗口、过期请求、回车选择、刷新与退出 |
| 回归 | Python 274 项测试、16 个子测试通过，含 [22 项会话归档测试](../tests/test_episode_threads.py)。[前端测试](../tests/episode_threads.test.mjs) 5 项及混合检索基准 18 个样例通过。Ruff、JS 语法、差异检查通过。两个端口健康，后台归档开启。切换前无运行中的抽取。00:15 尚未满 40 轮，未在正式库强制触发归档 |

**模型调用验证**　00:17 至 00:20 使用相同镜像、临时密钥和空白内存文件系统，未挂载正式数据。合成的上段归档同时包含展厅照明和无关的温室会话。本轮只说采用第二个方案并指定日期，另外 39 轮属于其他会话。正常触发一次归档，选中展厅这一轮，结果包含上段的冷白光方案和本轮日期，没有混入温室内容或第一个方案。1 条要点和 2 条事实均只引用本轮。Hermes 隔离配置调用 `gemini-4-neon` 两次，未回退。这个样例验证了上下文传入与证据限制，不能推断所有真实会话的指代都能正确还原。

### 本次备份与回退

备份在 NAS 的 `/volume2/docker/hakimi/memory/rollbacks/episode-threads-20261215-234343/`。内含应用、前一镜像、在线数据库快照、校验和及文件清单。6 个库已在断网环境通过完整性检查，并分别对私有区原话、归档、事实，公共区和 4 个会话抽样解密。密钥另行保管。

仅需撤销本次发布时，先复核当前运行版本、备份目录的 `SHA256SUMS`、后续代码改动和进行中的归档。确认待抽取任务已经完成，备份当前版本。从 `app-before.tar.gz` 恢复 `before.sha256` 列出的 11 个文件，移出 `after.sha256` 中新增的 `storage/archive_plan.py`、`storage/episode_threads.py` 和 `inspector_ui/episode_threads.js`。将 `hakimi-memory:before-episode-threads-20261215-234343` 标记为 `hakimi-memory:latest`，在应用目录执行 `docker compose up -d --no-deps --no-build --pull never --wait hakimi-memory`，检查双端口健康、安装包、星图数据与浏览器版本。保留当前数据卷及备份后的正常写入。

## 不限规模的星图

2026-12-15 22:49 直接核对正式接口和库内计数。两列使用同一份数据。原有图层开关、时间轴、权限范围都保留。小本本 16 条、笔记 4 篇和独立会话 4 个在两列中都已全部载入。

| 项目 | 旧版默认设置 | 新版不限 |
| --- | ---: | ---: |
| 可见节点 | 624 | 2,669 |
| 普通连线 | 568 | 2,921 |
| 原话 | 80 | 2,060 |
| 归档 | 40 | 102 |
| 事实，含已被取代的事实 | 220 | 223 |
| 实体 | 260 | 260 |
| 事实与实体关联 | 427 | 427 |
| BOISER 关联 | 18 | 18 |
| 对话跟进连线 | 2 | 27 |

- 默认请求为 `/api/graph/constellation?include_superseded=true&compact_events=true`。只点选原话才取完整内容。全部六项 `truncated` 均为假，所有连线都有两端。未认证访问返回 401。后续正常写入会改变数值。
- 正式星图发布前后，逐行核对事实 ID 与加密正文、实体关联及加密标签的摘要，结果相同。切换后重新使用旧版参数得到相同的窗口。共有 56 个包文件，源码和实际安装包均只变更 `diagnostics.py`、`inspector_app.py`、`inspector_ui/{graph_hud.js,constellation.js,index.html,styles.css}`。没有调整数据挂载、认证、网络或推理配置。
- 独立 Edge 通过已核实的 Tailscale 地址直连正式服务，普通刷新前后都是 2,669 个节点、2,921 条线，BOISER 面板列出 18 条关联。资源版本由 `261547ae94b5985f` 更新到 `783d5a2479cce928`。用户原有 Edge 窗口未能通过 Apple Events 核对。旧版设置迁移还在脱敏数据上做了同一标签页的升级测试。
- 本地全套 252 项测试、16 个子测试通过，含[不限量接口测试](../tests/test_constellation_scale.py)。Ruff、JS 语法、差异检查和混合检索基准 18/18 通过。合成库 4,434 个节点，在 1,440 与 390 像素宽的浏览器视口验证全览、图层与时间轴、按层调整、重置、关联翻页、按需加载与迟到响应处理。浏览器单独加载 22,170 个合成节点与 47,985 条边也能全览，未对相同规模的服务端查询做压力测试。

### 星图发布与回退

- 备份位于 DX4600 的 `/volume2/docker/hakimi/memory/rollbacks/graph-all-20261215-223904/`。保留 `app-before.tar.gz`、`image.tar`、`databases.tar`、`SHA256SUMS`、包文件清单和镜像 ID。在线备份使用各库独立的 SQLite 一致性快照。6 个库全部做过完整性检查，抽样解密了私有区、公共区和四个会话。归档文件不含密钥，恢复时需要原密钥。备份后仍有正常写入。
- 旧镜像标签为 `hakimi-memory:before-graph-all-20261215-223904`。仅回退星图时，核对当前镜像、归档校验和与后续代码改动，保留新版本，恢复这 6 个应用文件，将旧镜像标为 `hakimi-memory:latest`，在 NAS 应用目录运行 `docker compose up -d --no-deps --no-build --pull never --wait hakimi-memory`。复核两个健康端点、实际安装包和浏览器版本。保留现有数据卷。
- 此次旧版服务停止会取消后台任务。归档提交后还有单独的事实抽取请求。切换前检查最近的归档和正在处理的请求，避免在两步之间重启。12 月 16 日起新任务增加加密恢复标记，旧归档不会因此补写。

### 切换时中断的一次日常抽取

22:47:35 服务完成当晚第一份自然归档。22:48:42 开始切换服务时，原进程仍在等待这份归档的抽取结果。Hermes 于 22:49:44 返回，原进程已停止。20 轮原话与归档均保留，未写入本批抽取的事实。该批次与 11:39 快照的全量回放分开处理。

- 已将本次请求和原始结果通过管道在 NAS 内加密封存。备份目录下的 `held/` 包含密文、预演摘要和校验和。验证材料在 `experiments/graph-all-20261215-223904/interrupted-20261215-224735/`，不得把密钥、对话或候选正文放入 Git。
- 断网副本使用正式抽取逻辑和原回应，逐项核对请求内容、归档和允许的原话 ID。可生成 10 条新事实、46 条原话引用与 37 条实体关联，其中 10 个实体名称为新增，BOISER 增量为 0。已有事实、标签、归档和原话都保持一致。没有再次请求模型。
- 20 轮来自 10 个可确认的会话。1 条事实引用一个会话，6 条引用两个，3 条引用三个。37 条实体关联均有原话依据，但其中 9 条关联引用多个会话。跨会话可能属于同一项目，不能只据此确认或否定整条事实。建议暂存核对，未经单独确认不写入正式库。

## 上午的实体发布基线

线上状态核查于 2026-12-15 11:29 至 11:33（上海时间）。以下为当时观测值。

| 环境 | 核查结果 |
| --- | --- |
| 本地仓库 | `main` 上的 `a338ac7` 加工作区改动。接手时先用 `git status --short --branch` 查看未跟踪文件，尤其是实体规则、补关联工具和测试 |
| DX4600 | `hakimi-memory:entities-20261215-112645` 镜像 ID 前缀 `5d4c15cc0393`。安装包内 56 个文件与本地一致。只重建记忆服务，`hermes-agent` 仍为 `9af32d575099`。两者健康 |
| 部署目录 | NAS 上的应用位于 `/volume2/docker/hakimi/memory/app`，数据位于同级 `data/`。容器挂载数据到 `/app/data`。确认线上版本时核对运行镜像和包内文件，不能只看本地分支或 `latest` 标签 |

## 已经验证到哪一步

**Hermes 有两个方向的调用。** 主 Agent 通过 `http://hakimi-memory:12150/mcp` 访问记忆，当时用 `hermes mcp test hakimi-memory` 发现 7 个工具，原话会话版本增加到 9 个。反向调用由记忆服务发起，走 Hermes 的 `/p/memory-isolated/v1/chat/completions`。要确认某次聊天是否入库，还需核对原话记录。

| 工作 | DX4600 配置 | 证据 |
| --- | --- | --- |
| Zone 2 归档、事实和实体提取 | Hermes `gemini-4-neon`，`xhigh`，180 秒超时 | 隔离库用 8 轮合成对话跑归档与抽取，得到 8 条事实。预设 13 个实体全部命中，2 条自述的 BOISER 关联各自指向对应原话，转述的偏好未归给主人。两次模型调用均未回退 |
| Zone 1 群聊压缩 | 同一隔离配置，`low`，35 秒超时 | 合成的 3 条消息生成 2 条成员资料和 1 条纪事。与 Zone 2 分别记录失败和冷却时间 |
| AGY 语义检索 | `gemini-embedding-001`，768 维 | 正式库有 2,017 条 AGY 原话，6,660 个片段向量、27 个上下文向量，待处理数为 0 |

当时的备用模型是 Vertex `gemini-4-hydrogen`。上述合成测试在测试进程中禁用备用模型，未运行向量计算。新安装若留空 `HAKIMI_HERMES_ISOLATED_MODEL`，Zone 1 直接使用 Vertex。启用时核对实际指向的隔离配置，避免继承带私有记忆的主 Agent 地址。

**首批正式归档。** 11:33 有 36 条活跃原话，自动归档阈值为 40。22:47:35 归档 20 轮，Hermes 使用 `gemini-4-neon` 生成 5 条结构化要点，未回退。后续见[切换时中断的一次日常抽取](#切换时中断的一次日常抽取)。

**正式库和星图已验证。** 223 条事实中 221 条活跃，260 个不同实体。全库 `owner.entities_count` 统计事实与实体的关联，从 411 增到 427。星图接口的 220 条事实窗口中有一个 `@BOISER` 节点，关联从 2 条增至 18 条。原 Edge 页面重新拉取后仍为 624 个节点，连线从 572 增至 588。

- 77 份历史导入归档覆盖 1,540 条 AGY 原话，现有事实没有引用这些原话。24 份服务端归档中，22 份能追溯到 111 条事实，另外 2 份没有关联事实，原因未确认。
- 16 条回顾正文明确写了 BOISER。新关联的 `kind` 为 `mention`，没有虚构原话 ID。补写前后逐行比对，原有标签、事实正文、向量、去重键、热度、有效期和证据关系保持不变。再次预演同一范围新增为 0。

**本地验证**使用[首页的命令](../README.md#本地开发与验证)。服务端和客户端 240 项测试、16 个子测试通过，含 27 项[实体测试](../tests/test_entity_extraction.py)。Ruff 通过，内置混合检索基准通过 18/18 个样例。合成测试和基准只覆盖给定样本。

## 上午的实体发布与回退

- 正式执行前已对 SQLite 一致性备份做完整性和解密检查，用断网临时副本预演。正式事务同时校验 16 条关联和预演的 `plan_sha256`。复核时可在容器里运行 `python -m hakimi_memory.entity_backfill --dry-run --category turn_recap --entity BOISER`，留意之后的新记录。
- DX4600 受限目录 `/volume2/docker/hakimi/memory/rollbacks/entities-20261215-112645/` 保存 `owner.sqlite3`、`app-before.tar.gz`、校验清单和执行报告。旧镜像为 `hakimi-memory:before-entities-20261215-112645`，ID 前缀 `7a01a47df3c7`。版本切换用原镜像依赖和本地 wheel 离线完成。
- **代码回退**时先确认线上版本和后续改动，核对备份校验和，将旧镜像重新标记为 `hakimi-memory:latest`，在部署目录对该服务执行 `docker compose up -d --no-deps --no-build --pull never --wait hakimi-memory`。同步恢复对应源码前留存新改动。代码回退不会撤销已补的标签。
- **数据回退**要先备份当前库并比对两版。只对仍符合本次变更的 16 条记录在事务中恢复原加密载荷、撤销新增的 BOISER 索引并更新游标。若有后续修改，逐条复核。备份之后已有新对话，不要用旧库整库覆盖。

## 下次如何核对

外网使用 SSH 别名 `DX4600-remote`。在内网可换成 `DX4600`。以下命令只读。

```bash
ssh DX4600-remote 'docker inspect -f "{{.Name}} {{.State.Health.Status}} {{.Image}}" hakimi-memory hermes-agent'
ssh DX4600-remote 'curl --noproxy "*" -fsS --max-time 5 http://127.0.0.1:12150/v1/healthz'
ssh DX4600-remote 'curl --noproxy "*" -fsS --max-time 5 http://127.0.0.1:12151/api/healthz'
```

1. 用已有的 `owner` 或 `admin` 身份查看 `GET /v1/status` 的 `owner.events_active`、`owner.archive_threshold`、`pipeline.summarizer_backend` 和 `pipeline.agy_index`。路由健康标记只反映配置和冷却状态。
2. 在 Inspector 的 `GET /api/overview` 查看 `pipeline.llm_router` 里的 `primary_calls`、`isolated_calls`、`fallback_calls` 和 `failover_count`。计数随进程重启重置。Inspector 使用独立认证。
3. 分页查看 `GET /v1/episodes`，按 `created_at` 选取切换后生成的 `server_llm` 归档。列表优先按原话结束时间排序。检查 `model_meta` 的 `provider`、`model_name` 和 `used_fallback`。归档元数据只证明总结使用的模型，事实提取是另一次调用。
4. 分页查看 `GET /v1/facts?include_superseded=true`，在结果中匹配 `source` 等于 `episode:<归档 ID>` 的事实。核对 `evidence_event_ids` 是否属于该批次，检查 `entities` 和 `entity_origins`。自动关联的证据必须属于这条事实的证据。归档成功也可能没有新增事实。

复现实验时按[隔离实验说明](ENTITY_REBUILD.md#复现实验)使用快照与独立目录。现有 `archive-now` 处理活跃原话，无法回放这 77 份历史归档。重复写入相同去重键可能改变事实热度。实验副本缺少取样之后到达的记录，不能用来直接覆盖正式库。

## 交接模板

Codex 和 Antigravity 中的 Gemini 接手时先核对最新差异，交还时更新页首记录，保留尚未完成的任务。并行工作时各自填写负责的文件，由整合方汇总验证结果。稳定的操作说明放回首页。

```text
时间与时区 / 工作区 / 分支 / 基线提交
交接方向（Codex → Gemini 或 Gemini → Codex）
本轮目标与范围
Codex 负责的文件或验证项
Gemini 负责的文件或验证项
已完成 / 未提交文件 / 提交号或可访问的补丁
验证环境、命令、结果与未测项
上线情况 / 运行镜像 / 数据是否变更 / 如有变更如何回退
未决问题 / 下一步最小验证 / 哪些操作仍需用户决定
```
