# 在 Mac 上按需处理私人记忆的备用生成

DX4600 先向原来的 Hermes 请求结构化结果。私人生成需要备用时，NAS 才向 Mac 建立一条双向 TLS 连接。Mac 由 [launchd](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/CreatingLaunchdJobs.html) 接管本机套接字，由 [Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve) 将组网内的 TCP 请求转给它。一条连接只处理一次请求，结束后 Python 和本次 AGY 进程退出。Mac 远程登录、定时任务和反向 SSH 隧道均不需要。

| 工作 | 首选 | 备用或失败处理 |
|---|---|---|
| 私人事实抽取、兼容摘要、按需回顾 | 私人区已配置的 Hermes | AGY CLI `gemini-4-neon-xhigh`，Mac 不可用时后台批次保留为 active，下次再试。交互回顾失败后可重试 |
| 群聊压缩 | 隔离 Hermes | 原 Vertex `gemini-4-hydrogen`。未配置隔离 Hermes 时直接走 Vertex |
| 向量 | 原有 `gemini-embedding-001`，768 维 | 保留原配置和计费路径 |

## 数据如何流动

1. [路由器](../../src/hakimi_memory/pipeline/llm_router.py) 只允许 `zone="owner"` 进入 AGY。进入前按结构遮蔽已配置密钥和已知凭据模式。原话以分段和请求内别名交给模型。已遮蔽的正文仍可能包含私人信息。
2. [客户端](../../src/hakimi_memory/pipeline/agy_bridge.py) 从记忆容器拨到 `172.27.0.1:12152`。NAS 现有 Tailscale 容器采用用户态组网，仅在 Docker 网关启动[固定转发](mesh/start.sh)，只允许拨到 [Mac 的一个端口](mesh/dial-mac.sh)。中转端只看得到 TLS 密文。记忆容器没有 Docker 套接字、Tailscale 管理权限或 Mac 登录权限。
3. Mac 的 Tailscale Serve 将组网端口 12152 转到 `127.0.0.1:12152`。系统按连接启动 [worker.py](worker.py)。专用证书双方验证通过并核对协议后才允许启动 AGY。单次请求从标准输入进入 CLI，不带任意命令行选项。工具、自动记忆注入与回写均关闭。AGY 仍使用本机已登录账号的在线模型，可能在其默认目录保留会话。独立任务信封会被离线对账与备份扫描跳过。
4. 结果通过请求 ID、结构及既有证据检查后，才能由原有流水线写入。服务串行发起生成，至多 4 个请求等待，超时包含排队。请求失败不会改走私人 Vertex。端口探测不运行模型。服务空闲时没有询问 Mac 是否在线的心跳。

## 验证

在 Inspector 的「总览」检查两条备用路由。AGY 按需唤醒表示采用此模式，无法据此判断 Mac 当前是否可达。服务内指标随服务重启归零。显式探测使用独立进程，不改变主服务计数。

在 DX4600 做一次不调用模型的双向证书探测。

```bash
docker exec -i hakimi-memory python -I -B - <<'PY'
import asyncio
from hakimi_memory.config import Settings
from hakimi_memory.pipeline.llm_router import LLMRouter
async def probe():
    client = LLMRouter(Settings())
    try:
        assert client.agy_bridge is not None
        await client.agy_bridge.probe()
        print("mTLS OK")
    finally:
        await client.close()
asyncio.run(probe())
PY
```

在 Mac 检查入口和空闲状态。正常结果包括 TCP 转发到回环地址、没有 Funnel，以及处理结束后的 `state = not running`。

```bash
tailscale serve status
launchctl print "gui/$(id -u)/com.boiser.hakimi-memory-agy" | grep -E 'state =|runs =|last exit code'
```

遇到 `agy_offline` 时先确认 Mac 已唤醒、账号在图形界面登录、两端 Tailscale 可用。遇到 `agy_credentials` 或 `agy_tls` 时检查证书、时间和对应目录。遇到 `agy_cli_failed` 时用无私人内容的简单任务验证本机 AGY 登录。不要把密钥、完整提示或模型的原始错误贴入交接文件。

## 安装与轮换

以下记录本机路径和配对约定。新安装的 `HAKIMI_OWNER_LLM_FALLBACK` 默认为 `vertex`。只有两端均就绪后，才将该值设为 `agy_cli`。不动 `HAKIMI_LLM_FALLBACK_MODEL`、`HAKIMI_VERTEX_ENABLED` 或群聊配置。

- 双方分别用 Python 3.12 和项目已有的 cryptography 运行 [pair.py](pair.py)。在 NAS 用 `request <新目录>` 产生本地私钥和 `owner.csr`。只把 CSR 通过已验证的通道复制到 Mac。在 Mac 用 `issue <另一个新目录> --csr <CSR路径>` 签发两张专用证书。签发密钥只在内存中存在。只回传 `owner.pem` 与 `ca.pem`。两端私钥始终留在各自机器，私钥文件只对所有者可读。2026 年 12 月部署的证书在 2029 年 12 月 15 日 UTC 到期，届时应提前重新配对。
- NAS 把 `owner.key`、`owner.pem`、`ca.pem` 放入现有只读密钥挂载的 `agy-mac/` 子目录，使用运行用户 10001。将 `mesh/` 单独只读挂到现有组网容器的 `/opt/agy-relay`，启动命令使用 `["/bin/sh", "/opt/agy-relay/start.sh"]`，保留原网络、用户、状态目录与限制。脚本依赖当前镜像的 BusyBox nc、timeout 和 `/tmp/tailscaled.sock`。修改地址或端口时同步检查两端，禁止监听通配地址。
- Mac 安装目录用权限 0700，放入 `mac.key`、`mac.pem`、`ca.pem`、`worker.py` 和与 [AGY 技能](../../skills/agy-subagent/SKILL.md) 同版的 `scripts/agy_task.py`。用 `/usr/bin/python3 -I -B clients/agy_cli/launch_agent.py <目录> <新plist路径>` 生成配置。该脚本只写配置。验证后安装到 `~/Library/LaunchAgents/com.boiser.hakimi-memory-agy.plist`，在当前用户的 `gui/$(id -u)` 域执行 `launchctl bootstrap`。确认端口空闲后配置 `tailscale serve --bg --tcp=12152 tcp://127.0.0.1:12152`。不要开启 Funnel。
- 验收先测无证书拒绝和合法探测，再用虚构数据验证 AGY 输出与请求证据。确认群聊失败时只走群聊备用、Mac 离线时私人批次仍可重试。新版本重新复制技能脚本后再验证，独立安装的工作进程不会自动读取工作区的新代码。

## 回退

仅适用于[本次交接](../../docs/HANDOFF.md)对应的发布。核对镜像、配置和文件摘要，避免覆盖之后的版本。DX4600 在 `/volume2/docker/hakimi/memory/rollbacks/agy-private-20261217-0013/` 保留了 `rollback.sh`、镜像、前后源码、校验清单和加密备份。它只恢复旧代码、旧路由与组网配置，不覆盖数据库。旧版本会重新使用 Vertex 作为私人备用。Mac 的 `~/.hakimi-memory/agy-fallback/rollback-20261217-0013/rollback.sh` 仅撤销对应的转发与登录项，不清空其他 Tailscale Serve 配置。只关闭 Mac 端会让私人备用暂不可用。
