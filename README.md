# WorkBuddy2API-Hub — 国际版、国内版多账号网关中枢

**简体中文** | [English](README_EN.md)

> [!IMPORTANT]
> **官方群聊**：[https://t.me/wb2apihub](https://t.me/wb2apihub)
>
> **凭证安全**：本项目是本地部署网关，运行时需要在本地读取用户自行导入的账号凭证，才能调用官方接口；凭证保存在本地账号目录（源码新装为 `data/accounts/`，常规发行包为 `accounts/`）。项目不会把凭证上传到本项目的第三方服务器，也没有隐藏的凭证收集或上传逻辑。请立即关闭公网暴露，联系官方吊销全部 OAuth / 设备授权，确认旧 token 返回 `401` 后再重新授权。

> [!WARNING]
> **WorkBuddy 上游正在收紧对非官方客户端的识别与拦截。**
>
> - **封禁**：2026-10-23 下午起，非官方客户端的识别与拦截明显收紧。
> - **维护者**：近期工作压力增大，无法保证及时更新与响应。
> - **可用性**：上游可能随时进一步收紧，导致本项目不可用。
> - **账号风险**：使用非官方客户端造成的风控、限流或封禁，由使用者自行承担。
>
> **Upstream enforcement** tightened detection and blocking of unofficial clients from the afternoon of 2026-10-23. The maintainer is under increased workload and cannot guarantee timely updates or replies. The upstream may tighten further at any time; rate limits, account restrictions or bans caused by using an unofficial client are the user's responsibility.

本项目仅用于协议学习、研究与个人自用。请优先使用官方客户端，不要使用主账号，不要共享账号，也不要用于商业转售。

This project is for protocol research and personal use only. Prefer the official client, do not use your primary account, and do not resell or share access.

<p align="center">
  <a href="https://github.com/niyouqianma/workbuddy2api-hub/releases"><img src="https://img.shields.io/badge/Release-v2.7.3-2496ED?style=flat-square" alt="Version 2.7.3"></a>
  <img src="https://img.shields.io/badge/Python-3.9+-blue.svg?style=flat-square" alt="Python">
  <img src="https://img.shields.io/badge/API-OpenAI_Compatible-412991?style=flat-square" alt="OpenAI API">
  <img src="https://img.shields.io/badge/Dual_Realm-Intl_&_CN-0DBD8B?style=flat-square" alt="Dual Realm">
  <img src="https://img.shields.io/badge/License-MIT-green.svg?style=flat-square" alt="License">
  <img src="https://img.shields.io/badge/Maintenance-Resumed-0DBD8B?style=flat-square" alt="Maintenance resumed">
</p>

> **v2.7.3 正式版**补齐 Go 独立网关断流恢复、11-128 渠道指纹清洗、动态模型目录与免费模型计费修复，并解决 Codex `/v1/responses` 400、小浣熊桌面 UA 拦截、HTTPS 反代退登录死循环及未决账单解锁等问题。[Windows x64 整理版](https://github.com/niyouqianma/workbuddy2api-hub/releases/download/v2.7.3/WorkBuddy2API-windows-x64-v2.7.3.zip)，解压后双击 `WorkBuddy2API.exe`。从 v2.6.1 升级可继续使用 Python，登录后再决定是否转换账本。升级前请停服备份，阅读[升级、回滚与已知限制](https://github.com/niyouqianma/workbuddy2api-hub/blob/v2.7.3/docs/hybrid/Upgrade-2.7.0.md)。上方徽章标示稳定版。

> **Go 内核用不了？** [查看切回 Python 及回退旧版的详细步骤](#go-内核无法使用时如何回退)。优先推荐 v2.6.1，也可选择 v2.4.1。

## 核心特性

- **标准 API 兼容**：将 WorkBuddy（国际版/国内版）、CodeArts 与商汤小浣熊（Raccoon）封装为标准 OpenAI 格式（Chat Completions / Responses），无缝支持 Codex、Claude Code、NextChat 等各类客户端。
- **开箱即用与多端部署**：便携版免装环境（Windows 自带精简运行时），支持 Docker、NAS（群晖/飞牛）一键部署及 OpenWrt 路由器固件。
- **多账号池与出口隔离**：支持浏览器 OAuth 快速导入、每账号独立出口代理槽绑定、设备指纹隔离、自动故障转移与配额轮转。
- **自动化福利与签到**：内置国内版成长任务、星巴克 / 记者节运营活动、小程序任务、加油站签到与猫猫旅行，支持国际版每日活跃会话、国际版每日签到（默认开启，可在任务页关闭，升级时保留已关闭的设置）、CodeArts 与小浣熊自动签到；手机 App 对话、公众号关注与公益捐赠等必须真实完成的任务只提示、不伪造。
- **可视化管理看板**：提供 Web 仪表盘，支持实时请求日志、Token/积分透视、多 API Key 权限分发（模型/账号白名单）与额度护栏。
- **一键工作台启动**：`start-workbuddy-all.bat` 先用 `--probe-only` 检查端口上的实例是否健康，未运行才拉起网关并打开 WorkBuddy 工作台，避免重复启动或误连陌生服务。

> ⚡ **Vibe Coding 产物**：本项目为 100% Vibe Coding 协同产物——人类开发者提出架构与业务意图，AI 助手端到端完成逆向分析、链路调度、WAF 指纹脱敏与界面编写。

> 📌 **提交代码贡献前**：请先查看并**严格遵循**贡献手册 [`CONTRIBUTING.md`](CONTRIBUTING.md)——提交格式、测试门禁与端到端冒烟要求都在那里（AI / 智能体请特别注意其中的硬性规则节）。

---

## Python 经典内核的智能调度（开发中）

在「设置 → 并发与调度设置 → Python 运行模式」中选择，保存后重启网关。新安装及没有设置 `python_workers` 的用户默认使用智能自动。已经手动指定 1、2、4 或 8 的用户保留原设置。调整 Python 调度不会切换网关内核。

| 模式 | 计算子进程 | 积分查询与账号刷新 |
| --- | --- | --- |
| 智能自动（推荐） | 启动时为 0，持续出现计算拥堵才增加，最多 8 个 | 按资源和任务数量并行，合计最多 4 路 |
| 节能模式 | 始终为 0 | 串行，适合低内存设备 |
| 高性能模式 | 根据资源预启动并保留最多 4 个 | 根据资源设置上限，最多 4 路 |
| 自定义 | 可选 0、2、4、8 | 独立选择 1 至 4 路 |

智能自动每秒检查计算压力。首次扩容要求连续两次出现本地计算重叠，且主进程在每个采样周期消耗至少 0.6 秒 CPU 时间。已有子进程时，持续排队才会继续增加。空闲满 60 秒开始逐个释放，满 180 秒释放全部空闲子进程。每 5 秒重新检查可用内存和 CPU 数量，Linux 会尝试读取进程 CPU 集及 cgroup v2 限额。无法确定资源时采用保守配置。

停服后也可编辑 `settings.json`。`python_workers` 支持 `"auto"`、`"eco"`、`"performance"`，或自定义对象 `{"processes": 1, "threads": 3}`。为兼容旧设置，`processes` 为 1 表示只运行主进程，对应面板中的 0 个子进程。数字 2、4、8 表示额外的子进程数。网络并发仅影响批量任务，不改变对话并发上限。

- 主进程负责 HTTP、账号选择、配额、上游调用、流式传输和 SQLite 结算。子进程分担消息整理、工具配对、Responses 输入和 Messages 内容转换、大块 SSE 解析、长文本 Token 估算、账号模型排行和较大范围的积分换算。小块流式内容继续在当前请求中处理。子进程失败时只重算本地任务。
- 批量刷新账号、查余额和可选的活跃余额刷新共享最多 4 个并发查询名额，仍遵守原有批次间隔。积分估算和回填由主进程协调。
- 面板显示主进程及子进程的 PID、并发、CPU 和 RSS。Windows、Linux 支持采样，首次采样 CPU 显示为横线。主进程显示对话并发，子进程显示本地任务数。
- Python 存活探针可用 `/health/live`，完整信息仍用 `/health`。内置 TLS 子进程运行中退出后，自动模式会在后续请求到来时按 5、15、30、60、300 秒间隔尝试恢复。设置 `WB_BRIDGE_RECOVERY=0` 关闭恢复。

- 子进程默认 RSS 上限 256 MiB，可通过 `WB_WORKER_RSS_MB` 设置，最低 64 MiB。超过阈值后在空闲时回收，任务执行期间可能暂时超过阈值。每分钟采样一次，最多保存 24 小时内存统计，重启后重新计数。总内存峰值统计 Python 主进程与计算子进程，不含 TLS Bridge。
- Python 经典内核 SQLite 用量账本采用并发合并提交。首条直接写入，等待中的记录每批最多 32 条，队列上限 128 条，提交完成才返回写入结果。

本地验收可运行 `python tests/hybrid/bench_python_workers.py`。持续观测可运行 `python tests/hybrid/soak_python_workers.py --seconds 36000 --workers 4`。两者使用临时数据库和模拟上游。长时间测试请为临时 SQLite 账本预留足够的磁盘空间。

## 活跃账号余额自动刷新

设置环境变量 `WB_CREDIT_AUTO_SYNC=1` 并重启，可为有新请求的账号自动刷新余额。默认关闭。通常在请求结束 15 秒后刷新，同一账号至少间隔 60 秒，小浣熊默认 90 秒。CodeArts 和小浣熊缺少单次积分时，近期请求中的 ≈ 为余额差值按用量分摊的估算。其他客户端并发使用同一账号会影响估算，请以上游账单为准。

## Go 内核无法使用时，如何回退

升级到测试版 4 后，使用任一内核首次进入面板都要重新确认一次，包括在测试版 3 已经确认过的浏览器。弹窗会检测实际运行的内核，单独提示下次启动的选择。检测失败时请点击「重新检测」。选择继续当前内核无需重启，查看独立项目不会关闭选择框。

当前两个仓库同步维护内核及面板。首次登录时，面板检测正在运行的内核，单独显示下次启动选择。检测超时可重试。使用模拟数据测试时，Go 可直接回退到 v2.6.1，无需先切换到 Python。回退前请停服并完整备份。

使用统一启动器且未锁定内核时，在「设置 → 网关内核」中可以来回切换。Go 切换到 Python 会等待在途请求结束并自动重启。Python 切回 Go 需保存选择后重启启动器或容器。切换沿用当前账号、配置和 SQLite 账本，建议操作前做一次全量备份。若有未决结算，请先核对账本。

**如果升级后无法启动，或常用客户端在 Go 下反复报错，优先试用当前版本的 Python 内核。** 如果仍然无法使用，建议先退回 [**v2.6.1**](https://github.com/niyouqianma/workbuddy2api-hub/releases/tag/v2.6.1)。此前一直稳定使用 2.4 系列的用户，也可以选择 [**v2.4.1**](https://github.com/niyouqianma/workbuddy2api-hub/releases/tag/v2.4.1)。

| 你的情况 | 推荐方案 | 用量数据如何处理 |
|---|---|---|
| 面板能打开，想保留升级后的用量 | 在当前版本切换到 Python | 继续使用当前账本，无需转换回 JSONL |
| 需要恢复 Go 引入前的 Python 版本 | 优先选择 [v2.6.1](https://github.com/niyouqianma/workbuddy2api-hub/releases/tag/v2.6.1) | 支持 SQLite，建议恢复当时的完整备份 |
| 原来使用 v2.4.1，保留了配套备份 | 选择 [v2.4.1](https://github.com/niyouqianma/workbuddy2api-hub/releases/tag/v2.4.1) | 使用旧版 JSONL 用量记录，不能直接读取新版 SQLite 主账本 |

### 方案一：保留当前版本，切回 Python

1. 在「设置 → 网关内核」选择 Python，保存后按提示重启。在面板确认实际运行内核，再用原客户端发送一条简短请求。
2. 如果面板打不开，使用统一启动器的用户可以设置环境变量 `WB_GATEWAY_ENGINE=python` 后重新启动。Docker 用户可在原服务的 `environment` 列表中添加 `- WB_GATEWAY_ENGINE=python`，然后执行 `docker compose up -d --force-recreate wb-proxy`。如果服务名不同，请替换为实际名称。
3. 环境变量会锁定内核。以后要恢复面板选择，请移除该变量并重启，Docker 需要重新创建容器。若启动日志提示账本仍有未结算请求，请先处理账本异常，保留原始数据和日志。

### 方案二：恢复旧版本程序和配套数据

> [!WARNING]
> **先停服备份，再降级。** 恢复旧快照后，快照之后产生的用量、账号和设置变更不会自动合并。没有升级前备份时，优先使用方案一。请勿让旧程序直接写入唯一一份新版数据，也不要同时启动两个实例共用同一数据目录。

1. **保留现状。** 暂停自动更新，等待正在处理的请求结束并停止网关。将整个数据目录另存到其他位置。Windows 整理版通常为 `data/`，标准包请保留 `accounts/`、`usage/` 和其他自定义数据目录。Docker 还要保存 Compose 文件、`.env` 和所有挂载卷的内容。
2. **Windows。** 从上表的发布页下载旧版完整包，解压到新目录。将该版本的备份恢复到旧包对应目录，确认 `accounts/` 与 `usage/` 的位置，再运行旧包的 `start-wb-proxy.bat`。不要覆盖现有安装目录。
3. **Docker / NAS。** 在原 Compose 项目中，将 `wb-proxy` 的 `image` 固定为下表中的一个版本，保留原端口配置，将 `/app/accounts`、`/app/usage` 的宿主机路径指向旧版备份的工作副本。移除仅适用于 Go 的启动参数和环境变量，使用旧镜像默认入口。不要执行 `docker compose down -v`。

   | 版本 | Docker 镜像 |
   |---|---|
   | v2.6.1（优先） | `ghcr.io/niyouqianma/workbuddy2api-hub:v2.6.1` |
   | v2.4.1 | `ghcr.io/niyouqianma/workbuddy2api-hub:v2.4.1` |

   ```bash
   docker compose pull wb-proxy
   docker compose up -d --no-build wb-proxy
   docker compose logs --tail=50 wb-proxy
   ```

4. **核对结果。** 登录面板，核对版本、账号数量、API Key 权限和历史用量，再测试普通对话与流式输出。确认可用前请保留新旧两份备份。需要停留在旧版时，请保持版本固定，避免自动更新切回 `latest`。

更多说明请参阅[升级与回滚指南](https://github.com/niyouqianma/workbuddy2api-hub/blob/v2.7.3/docs/hybrid/Upgrade-2.7.0.md)。上游服务异常或账号受限时，回退版本也可能无法恢复调用。

---

## 一、快速启动

### 1. 本机运行

**统一启动器如何选择内核**。Windows 完整包的 `start-wb-proxy.bat`（含局域网和可见窗口版）、`start-go-panel.bat` 与 Docker 默认入口均通过 `wb_upgrade.py` 启动。留空 `WB_GATEWAY_ENGINE` 时，按以下情况选择。

| 启动场景 | 实际行为 |
|---|---|
| 全新安装 | 优先尝试 Go。预检通过后创建 SQLite 主账本，由 Go 监听端口并托管 Python 管理面板。 |
| 检测到旧 Python 数据，尚未选择内核 | 通常先启动 Python，登录后显示升级向导。已有 SQLite 也可能提示，JSONL 可在向导中转换。 |
| 已在统一启动器中选择内核 | 沿用保存的选择。在「设置 → 网关内核」核对当前运行状态。 |

自动选择 Go 时，若可执行文件缺失或无法执行，且鉴权和账本检查允许，可回退 Python。配置校验失败、备份失败或存在未决结算时可能阻止启动。切勿删除账本来绕过检查。

- **Windows**：双击 `start-wb-proxy.bat`（静默后台运行 + 独立日志窗口）；如需前台控制台窗口，双击 `start-wb-proxy-visible.bat`。
- **macOS / Linux**：双击 `start-wb-proxy.command` 或在终端执行 `./start-wb-proxy.sh [端口]`（默认 8788，需要 Python 3.9+）。
- **局域网共享模式**：运行 `start-wb-proxy-lan.bat`（Windows）或 `./start-wb-proxy-lan.sh`（macOS/Linux），首次启动将自动生成高强度 API Key 并在控制台打印。
- 启动后访问：
  - **Web 看板**：`http://127.0.0.1:8788/`（默认访问密码 `admin`，首次登录请在设置中修改）
  - **API 地址**：`http://127.0.0.1:8788/v1`

### 2. Docker 部署

**升级至 v2.7.3** 时，请在原 Compose 项目中保留卷、端口和密钥，使用镜像默认入口。确认镜像可拉取后，按下方 Compose 示例部署。稳定版用户可使用一键脚本或将示例中的标签改为 `:latest`。

**方式一：稳定版一键脚本**

```bash
# 官方源（直连 GitHub 环境）：
curl -fsSL https://raw.githubusercontent.com/niyouqianma/workbuddy2api-hub/main/quick-deploy.sh | bash

# 国内网络 / NAS 加速：
curl -fsSL https://gh-proxy.com/https://raw.githubusercontent.com/niyouqianma/workbuddy2api-hub/main/quick-deploy.sh | sudo bash
```

> 公网部署或配合反向代理：在管道前指定 `WB_DEPLOY_MODE=public bash`，并搭配 Nginx / Caddy / Cloudflare Tunnel 配置 TLS。

**方式二：单文件 Docker Compose（固定正式版）**

```yaml
services:
  wb-proxy:
    image: ghcr.io/niyouqianma/workbuddy2api-hub:v2.7.3
    container_name: wb-proxy
    restart: unless-stopped
    ports:
      - "8788:8788"
    environment:
      - PORT=8788
      - TZ=Asia/Shanghai
    volumes:
      - ./accounts:/app/accounts    # 账号凭据与配置（持久化）
      - ./usage:/app/usage          # 用量流水日志（持久化）
```

更新镜像：`docker compose pull && docker compose up -d`。群晖 Synology / 飞牛 / 绿联等 NAS 容器部署与权限说明见 **[docs/NAS-DOCKER.md](docs/NAS-DOCKER.md)**。

Docker 镜像在构建阶段已经编译好当前架构的 Go/uTLS 桥，容器内不需要 Go。
Docker 默认入口通过 `--lan` 监听容器内所有接口。仅本机使用时，可将端口映射改为 `"127.0.0.1:8788:8788"`。

### 3. 从源码启动（跳过升级向导）

在仓库根目录使用 Python 3.9 或更高版本执行以下命令。

```sh
python -X utf8 backend/wb_proxy.py --port 8788
```

此入口依次读取 `--gateway-engine`、`WB_GATEWAY_ENGINE` 和 `settings.json` 中的 `gateway_engine`，均未指定时使用 Python。需要迁移向导时请使用统一启动器。

- **源码目录**。启动脚本保留在根目录。Python 模块位于 `backend/`，其中包括 `backend/wb_webgateway/`。看板入口为 `frontend/dashboard.html`，静态资源位于 `frontend/web/`，Go 网关模块位于 `gateway/`。
- **数据目录**。源码新装默认使用 `data/accounts/` 和 `data/usage/`。已有的根目录 `accounts/` 和 `usage/` 会自动识别，可继续原地使用，无需搬迁。如果根目录和 `data/` 都存在实际数据，启动器会停止。请先分别备份，核对后只保留一套活动数据。
- **发行与部署**。常规发行包、Docker 镜像和 OpenWrt 包内部沿用扁平布局，原有挂载保持不变。Windows 整理版请参阅[迁移指南](https://github.com/niyouqianma/workbuddy2api-hub/blob/v2.7.3/release/windows_clean.md)。

源码用户如需运行 Go 网关，先在仓库根目录构建，再用根目录启动脚本运行。Windows PowerShell 示例：

```powershell
go -C gateway build -buildvcs=false -o ../bin/wb-gateway.exe ./cmd/wb-gateway
.\start-go-panel.bat
```

Linux 和 macOS 可执行 `go -C gateway build -buildvcs=false -o ../bin/wb-gateway ./cmd/wb-gateway`，然后运行 `python3 -X utf8 backend/wb_upgrade.py` 进入升级向导。原有 `./start-wb-proxy.sh` 继续按配置直接启动。二进制文件保存在仓库根目录的 `bin/` 下。

### 4. Python 出站 TLS 桥（默认 `auto`）

以下设置适用于 Python 出站请求。`WB_TLS_FINGERPRINT=python` 选择 Python/OpenSSL，不会切换网关内核。未显式配置时默认使用 `WB_TLS_FINGERPRINT=auto`。
网关会先尝试随包 Go/uTLS 桥；桥二进制缺失、架构不支持、启动失败、桥进程运行中
退出，或当前请求使用自定义 CA / 不兼容代理时，自动回退 Python/OpenSSL。
回退只发生在当前进程内，不会反复拉起失败的桥，也不会改变原来的代理出口和证书
校验。便捷版、Docker 和 OpenWrt 的受支持架构包都自带对应桥，用户不需要安装 Go。

需要强制指定时：

```sh
WB_TLS_FINGERPRINT=python   # 强制 Python/OpenSSL
WB_TLS_FINGERPRINT=node     # 强制桥；桥不可用时报明确错误
```

`node` 模式下不要设置 `WB_TLS_BRIDGE=off`，否则会按显式关闭桥处理而走 Python。
OpenWrt 使用 `uci set workbuddy2api.main.tls_mode='auto'`、`'node'` 或 `'python'`。
实际模式、最近路线和回退原因可在 `/health`、`/settings` 及面板网络设置中查看。
降级到不识别 `auto` 的旧版本前，请临时设置 `WB_TLS_FINGERPRINT=python`。
逐路径头顺序、代理/桥头隔离和未修改项见
[`docs/OUTBOUND-HEADER-AUDIT.md`](docs/OUTBOUND-HEADER-AUDIT.md)。

### 5. CodeArts 原生第三出口

网关内置进程内直连华为云 CodeArts，支持聊天 SSE 协议转换与自动签到，无需单独运行第三方桥接服务：
1. 打开看板 →「设置 → CodeArts 接入」，勾选「启用 CodeArts 出口」并保存；
2. 切换至看板顶部「CodeArts」视图，点击「+ 添加账号 (OAuth)」完成华为云授权；
3. 在「设置 → API Key」中新建 Key 并绑定出口为 `CodeArts`（或全局通用）即可调用。

CodeArts 的模型 ID 按上游目录**精确匹配**：`deepseek-v4.1-flash` 与
`deepseek-v4.1-flash-1017` 是两个独立模型，不会互相别名或静默回退。
`/v1/models?realm=codearts` 返回的是账号当前可用的真实目录 ID；调用时请直接使用
返回的完整 ID。

### 6. 小浣熊（商汤 Raccoon）原生第四出口

网关内置进程内直连商汤小浣熊（`office-raccoon` / `xiaohuanxiong.com`），支持对话、流式/非流式响应、生图与改图、单飞续期与自动签到：
1. 打开看板 →「设置 → 小浣熊 (Raccoon) 接入」，勾选「启用小浣熊出口」并保存（默认关闭，不影响既有出口）；
2. 切换至看板顶部「小浣熊」视图，点「+ 添加账号 / 导入」，任选以下三种方式完成接入：
   - **浏览器 OAuth 环回授权**：支持本机 `/auth/callback` 自动回跳，也支持远端手动粘贴回调 URL；
   - **本机桌面端 `auth.json` 只读扫描与一键导入**：扫描本机 Office Raccoon 客户端凭据并脱敏预览后导入；
   - **粘贴凭据直接导入**：支持完整 `auth.json`、回调链接、`ac_...` 授权码、裸 JWT 或 `refresh_token`。
3. 对话与图像接口：
   - 对话：支持 `/v1/chat/completions`、`/v1/responses` 与 `/v1/messages`，自动兼容 `title` 请求头转移、思考模型 `temperature` 剥离、`min_output_tokens` 兜底及超范围 `max_tokens` 自动夹紧重发；
   - 生图 / 改图：支持 `/v1/images/generations` 与 `/v1/images/edits`（`multipart/form-data`，模型 `raccoon-image-gen` 及兼容别名），自动夹紧超限尺寸（3840 / 3840×2160）；
   - 在「设置 → API Key」中新建 Key 并绑定出口为 `小浣熊`（或通过 `/v1/models?realm=raccoon` 发现目录）。

---

### 数据备份与恢复

在「设置 → 系统与维护 → 数据备份与恢复」可下载全量 ZIP，包含账号、设置、完整用量流水（含归档段）和已配置的订阅桥数据。备份里的账号凭证与 API Key 应私下保管。

导入 ZIP 后先校验，再点「安排恢复」。下一次重启网关时替换对应数据目录，恢复前的数据保留在各数据目录的 `.wb-data-backup/<备份 ID>/previous/`。如果备份里有面板密码，重启后使用备份中的密码登录。

### Go 开发分支可选设置

以下开关适用于 Go 分支开发构建，新安装默认关闭。可在管理面板的内核设置中保存四项 Go 策略，查看实际生效值。环境变量优先，设为 1 开启，设为 0 关闭，移除后重启恢复配置文件的设置。本机面板免密只能通过环境变量开启。

| 环境变量 | 作用 |
|---|---|
| `WB_PANEL_LOOPBACK_OPEN` | 允许通过本机回环地址直接访问管理面板。推理 API 仍按原配置鉴权。仅限可信单用户电脑，其他本机进程也能管理面板。共享主机、反向代理和端口转发环境请勿开启。 |
| `WB_GO_AUTO_ROUTE` | 未指定出口时，按模型、账号权限和出口优先级选择国内版、国际版、CodeArts 或小浣熊。可能改变计费，仍受 API Key 权限约束。 |
| `WB_GO_AUTO_TRIM` | 请求超出 10,200,000 字节预算时尝试裁剪较早的历史消息，可能丢失上下文。 |
| `WB_GO_CONTEXT_GUARD` | 对 CodeArts 预估上下文用量，必要时降低输出上限或提前返回错误。 |
| `WB_GO_RETRY_TRANSIENT` | 对返回明确 JSON 错误且没有输出和用量的 500、502、503、504 尝试换号一次。上游仍可能计费，谨慎开启。 |

流式输出中断且上游未返回用量时，Go 独立网关会在账本记录异常并保留该密钥的预留额度。面板显示待核对笔数。请对照上游账单核实，缺失用量不代表免费。数据库写入失败仍会暂停接单。

Go 原生 Chat、Responses、Messages 的入口上限默认 32 MiB，可通过 `max_payload_mb` 调整。请求超过入口上限会直接返回 413，自动裁剪只处理已经接收的请求。

## 二、账号接入与 API Key 权限

### 1. 账号添加与代理出口绑定
- 打开看板 `http://127.0.0.1:8788/`，点击「+ 添加账号 (OAuth)」，在浏览器中完成官方登录授权即可自动入库。
- **独立代理出口槽（Proxy Slot）**：在看板中可按需配置并命名 HTTP/SOCKS5 出口代理（支持账号密码认证），支持将账号与特定代理槽位绑定，账号身份请求与出站调用均自动走该代理。

### 2. 多 API Key 权限管理
- 「设置」页支持创建多个独立 API Key：
  - **出口绑定**：可固定走国际版、国内版、CodeArts 或小浣熊；
  - **模型限制**：支持通配符白名单（如 `deepseek*`, `gpt-6-astra`），违规请求本机直接返回 400；
  - **账号白名单**：可精确限定该 Key 仅允许调度的账号范围；
  - **用量透视**：数据看板按 Key 独立统计调用次数、Token 消耗、缓存命中与积分。

---

### 3. 积分保护

在设置页的「积分保护」中配置。适用于 WorkBuddy 国内版和国际版账号，默认关闭新增规则。国际版和国内版默认继承全局，取消继承后四项设置整组覆盖。原有「保留积分」仍是下限，单账号覆盖优先。

| 设置 | 生效条件 |
|---|---|
| 停止新会话阈值 | 可用余额小于等于阈值时，只允许仍有绑定的付费对话继续。设为 0 关闭；建议高于最低保留积分。 |
| 付费请求预检 | 将预估费用从可用余额中预占，完成后按上游实际扣分结算。余额减去本次预估等于保留线时允许派发。 |
| 最低单次预估积分 | 预检时使用该值与历史估算中的较大值。没有可用样本且此项为 0 时，只检查余额阈值并限频提示。 |
| 余额过期时间（小时） | 设为正数后，余额未知或超过有效期的账号暂停付费派发。0 沿用原有余额检查。 |

例如，保留 100 分、停止新会话阈值 300 分时，余额 150 分的账号只能继续已有会话。若本次预估消耗 128 分，开启预检后即使已有绑定也会跳过这个账号。没有其他可用账号时拒绝派发。Go 网关可通过稳定的 `X-Session-ID` 或 `conversation_id` 识别同一会话，绑定按 API Key 和区域隔离。绑定过期或重启后不保证延续。图片、视频不受新会话阈值限制。已识别的免费模型及打卡任务不受新增规则影响。

对话按同区域、同模型最近最多 64 条有效付费记录的最高积分/Token 比率估算。输入按 UTF-8 字节数保守计算，输出取请求的 Token 上限，未指定时按 4096 估算。图片和视频沿用各自的价格估算。**预检无法保证上游实际扣费绝不突破保留线**，长回复、缓存命中变化、其他客户端同时消耗以及过期余额都可能造成偏差。建议按实际模型和账本设置最低估值与余额有效期。面板会显示仅已有会话、积分保护、余额过期及预占积分等状态。

## 三、客户端接入配置

- **Base URL**：`http://127.0.0.1:8788/v1`（局域网为 `http://<局域网IP>:8788/v1`）
- **API Key**：看板「设置」中添加并绑定的 Key
- **模型名称**：调用 `/v1/models` 中列出的任意官方对齐模型 ID（如 `deepseek-v4.1-flash`, `gpt-6-astra`, `hy3`）

**Codex CLI / Responses API**

```bash
export OPENAI_BASE_URL="http://127.0.0.1:8788/v1"
export OPENAI_API_KEY="你在看板设置中添加并绑定的API_Key"
```

**Claude Code / Anthropic Messages（实验性）**

网关支持实验性 Messages 协议适配，因长会话缓存命中率差异，默认关闭：
```bash
# 网关端设置 WB_ENABLE_ANTHROPIC_MESSAGES=1 开启后生效：
export ANTHROPIC_BASE_URL="http://127.0.0.1:8788"
export ANTHROPIC_API_KEY="你在看板设置中添加并绑定的API_Key"
```

**Claude 桌面版直连（`claude-*` 模型名）**

Claude 桌面版的「第三方推理」只接受 `claude-*` 形式的模型 ID，网关按前缀把它映射到真实模型，回显的是真实 ID：

| 客户端填 | 实际调用 |
|---|---|
| `claude-sonnet-5` | `deepseek-v4.1-flash` |
| `claude-opus-4-1` | `deepseek-v4-pro` |
| `claude-haiku-4-5-20251001` | `deepseek-v4.1-flash` |

同一套入站钩子还把客户端自造的推理档位 `xhigh` / `ultra` 归一化成上游的 `max`（模型自己声明该档位时保持原样），日志里能看到 `effort_from=… effort_to=…`。映射表、开关、`thinking.budget_tokens` 的换算与验收命令见 **[docs/CLAUDE-DIRECT-AND-EFFORT.md](docs/CLAUDE-DIRECT-AND-EFFORT.md)**。

---

## 四、常用环境变量

RC1 统一启动器用 `WB_GATEWAY_ENGINE` 选择内核。显式设置会跳过首次向导并锁定面板切换，清除该变量并重启后恢复自动选择。指定 `go` 仍须通过预检，缺少 Go 程序时不会自动回退。旧 JSONL 账本请用向导转换，指定内核不能代替转换确认。

旧开发文档中的 `WB_GATEWAY_DEEP`、`WB_RESIDENT_WORKER`、`WB_GO_PARENT` 由进程内部管理，统一启动器会清除外部传入的值。无需手动设置 `WB_GATEWAY_NATIVE_ROUTES`。下表中的 Python 协议、日志和出站选项仅适用于实现了对应功能的请求路径。

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `WB_GATEWAY_ENGINE` | 留空 | 统一启动器自动选择，或指定 `python` / `go`。Docker 修改服务环境后需重建容器。 |
| `PORT` | `8788` | 网关监听端口 |
| `API_KEY` | 自动生成 | 初始 API Key（看板配置多 Key 后优先由看板管理） |
| `WB_DEPLOY_MODE` | `lan` | 供 `quick-deploy.sh` 选择部署方式，可选 `lan`、`local`、`public` |
| `WB_MAX_PAYLOAD_BYTES` | `16777216` | 单请求体上限（字节，默认 16MB，支持 1–256 MB） |
| `WB_USAGE_ROTATE_BYTES` | `8388608` | 用量日志的轮转阈值（字节，默认 8 MiB）。`0` 停止新轮转。备份和降级见 [用量目录说明](data/usage/README.txt) |
| `WB_CHAT_SLOT_WAIT` | `30` | 并发槽位的等待秒数：全局对话槽位与 Key 级 `concurrency_limit` 共用这个预算，等到才有名额，超时仍按 429 拒绝 |
| `WB_ENABLE_ANTHROPIC_MESSAGES` | `0` | 是否开启实验性 Anthropic Messages 协议转换 |
| `WB_CLAUDE_ALIASES_ENABLED` / `WB_EFFORT_ALIASES_ENABLED` | `0` | 按需设为 `1` 开启 Claude 前缀映射 / 推理档位归一化 |
| `WB_CLAUDE_ALIASES` | 内置表 | `claude-*` 前缀映射整表替换（`prefix=target` 或 JSON 对象），`off` 关闭。默认 `claude-opus*=deepseek-v4-pro`、`claude-sonnet*` / `claude-haiku*=deepseek-v4.1-flash` |
| `CLAUDE_ALIAS_OPUS` / `CLAUDE_ALIAS_SONNET` / `CLAUDE_ALIAS_HAIKU` | 内置表 | 只覆盖某一族的映射目标，其余沿用默认 |
| `WB_EFFORT_ALIASES` | `xhigh:max,ultra:max` | 推理档位别名表；客户端发来的档位模型不支持时改写成目标档位，`off` 关闭（逐字节透传） |
| `WB_BACKGROUND_MODEL_TARGET` | 留空 | 后台模型别名改写目标（如 DSH 客户端自动映射） |
| `WB_CA_BUNDLE` | 留空 | 自签根证书路径（供抓包调试或中间代理使用） |
| `WB_CN_CHAT_UPSTREAM` | 官方默认 | 国内版出站代理地址 |
| `WB_IDENTITY_OS` | 宿主系统 | 仅 CLI 身份：覆盖 `x-stainless-os`（如 `Linux` / `Windows`） |
| `WB_IDENTITY_ARCH` | 宿主架构 | 仅 CLI 身份：覆盖 `x-stainless-arch`（如 `x64` / `arm64`） |
| `WB_IDENTITY_NODE_VERSION` | 官方默认 | 仅 CLI 身份：覆盖 `x-stainless-runtime-version` |
| `WB_SANITIZE_LOOSE_BILLING` | `0` | 计费头的宽松兜底：严格解析认不出时，按「像计费头」（含 ≥2 个 `cc_*=` / `cch=` 键值、且不超过 400 字符）整段删除。默认关闭，保持 #853 之后的严格语义；客户端改字段名导致每轮前缀命中率归零时才需要打开 |
| `WB_MSGSTAT_SHARDS` | `0` | 单发 `/v1/messages` 请求收敛到几个账号上（0 = 关闭）。打开后同一 *(key, 模型, system, tools)* 组合的一次性调用固定复用 ≤N 个账号，避免被首条 user 文本打散到整池；上游 prompt 缓存按账号存放，换号即整段重付 |
| `WB_MSGSTAT_DAILY_SALT` | `1` | 上一条的亲和键带当天日期盐，每天各桶重新开一次；`0` 关闭（键跨天不变） |
| `WB_PROXY_CATALOG_REMOTE` | `on` | 自动拉取上游产品目录（`/v3/config`）的总开关。设为 `off`（或 `0` / `false` / `no`）后，请求触发、启动预热、每日兜底、端点兜底都不再自动请求上游，改为回放上次成功拉取后落盘的存档目录（倍率等实时字段保留）；面板手动刷新不受影响。不设置时行为与原版完全一致。出口 IP 被上游静默丢弃、或不希望目录流量占用指定出口时使用 |

遇到上游 `400 / 11-128` 时，先按 [`docs/TROUBLESHOOTING-11-128.md`](docs/TROUBLESHOOTING-11-128.md) 收集同一请求的
身份、最小请求和提示词对照结果；不要先轮换账号。

遇到刷新失败 `invalid_grant` / 面板提示「不可续期」（`refresh token revoked`）时：WorkBuddy / CodeArts 的 refresh token 是一次性轮换凭证，常见诱因是**同一账号在多台机器或与官方客户端同时触发续期**（后者消耗了旧 token 导致网关手里的 refresh token 被吊销）。此时应直接在看板重新扫码登录，并避免同一凭证同时在多实例间开启保活刷新。

---

## 五、主要 API 端点

| 接口 | 方法 | 端点 | 说明 |
|---|---|---|---|
| 聊天补全 | `POST` | `/v1/chat/completions` | 标准 OpenAI 聊天接口（支持流式 SSE 与思维链回填） |
| 交互式响应 | `POST` | `/v1/responses` | OpenAI Responses 协议接口（Codex 专用） |
| 语音合成 | `POST` | `/v1/audio/speech` | OpenAI 兼容 TTS（WAV / PCM，需在媒体页开启） |
| 语音转写 | `POST` | `/v1/audio/transcriptions` | OpenAI 兼容 ASR（multipart，需在媒体页开启） |
| 模型目录 | `GET` | `/v1/models` | 获取当前出口对齐的官方可用模型列表 |
| 生图 | `POST` | `/v1/images/generations` | 文生图 / 图生图（始终可用，按媒体号池自动选出口） |
| 生视频 | `POST` | `/v1/videos` | 异步生视频任务提交（本地并发排队与空闲调度） |
| 视频状态 | `GET` | `/v1/videos/<id>` | 轮询视频生成进度与结果 |
| 产物下载 | `GET` | `/v1/videos/<id>/content` | 下载视频 MP4 产物直链 |
| 图片去水印 | `POST` | `/v1/images/strip-watermark` | 裁掉画面底部的水印留白（本地后处理，不扣积分；需在设置中启用） |
| 文本嵌入 | `POST` | `/v1/embeddings` | OpenAI 兼容向量接口，上游模型 `bge-m3`（需在设置中启用） |
| MCP 服务 | `POST` | `/mcp` | MCP 2025-06-18 无状态 JSON-RPC，提供生图 / 生视频 / 去水印及只读预检工具（`get_credit_balance` / `get_model_remaining`） |
| 健康检查 | `GET` | `/health` | 网关运行状态、可用账号数与就绪模型分布 |
| 创建账号授权请求 | `POST` | `/v1/accounts/authorize` | 按 `realm=cn` 或 `intl` 生成一次性浏览器授权链接 |
| 查询授权状态 | `GET` | `/v1/accounts/authorize/<request_id>` | 查询浏览器登录结果；成功后账号自动写入账号列表 |
| 读取账号列表 | `GET` | `/v1/accounts?realm=cn\|intl` | 返回指定版本的脱敏账号列表 |

---

## 六、测试验证

在仓库根目录运行测试和项目工具。先设置 `PYTHONPATH=backend`，让 `import wb_settings` 等顶层导入生效。PowerShell 可在当前会话执行 `$env:PYTHONPATH = "backend"`。

```bash
export PYTHONPATH=backend
python -X utf8 tests/run_all.py            # 全部套件
python -X utf8 tests/run_all.py realm      # 只跑名字里含 realm 的
```

- 385 个套件：291 个 Python + 94 个 JS；JS 需要 PATH 上有 `node`，缺失时会跳过并提示。
- `tests/_mobile_check.py` 是独立的 Playwright 手机/桌面布局检查器（需自行安装 Playwright），按需手动运行，不在上面的套件集里。
- `tests/_visual_recent.py` 是同一类手动检查器：用合成 fixture 起一份 1480 宽的「请求列表」，验证失败徽章点开的详情弹窗、四个过滤下拉真的把参数发到 `/usage/recent`，并把列表 / 弹窗 / 筛选条截图写到系统临时目录的 `wb-visual-recent/`。
- CI（`.github/workflows/tests.yml`）跑同一条命令：Ubuntu 上 python 3.9 与 3.12（3.9 是本项目声称的最低版本），Windows 上 python 3.12；推送 `v*` tag 时额外断言 **tag == 源码版本**（`-ci` 演练 tag 豁免）。

---

## 七、版本更新记录 (Changelog)

### Unreleased

- **实时积分扣减**：新增 `realtime_credit_deduct` 开关（默认开启，保持现有非零 credit 行为）。WorkBuddy 国内版/国际版响应中的 `credit` 在请求结束时立即扣到对应账号；CodeArts 沿用累计差值，小浣熊沿用余额刷新；Go native / Go policy 统一走同一幂等扣减 hook。usage 行记录 `credit_applied` 与 `credit_source`，防止重复扣减并便于对账。

本版更新与完整历史版本请查阅 [**docs/CHANGELOG.md**](https://github.com/niyouqianma/workbuddy2api-hub/blob/main/docs/CHANGELOG.md)。

---

## 八、致谢与引用声明 (Credits & References)

在协议逆向、风控规避、任务链路与工程化设计过程中，本项目参考、吸纳并致谢以下优秀开源项目与技术成果（排名不分先后）：

### 核心逆向与协议参考
- **[Sliverkiss/workbuddy2api](https://github.com/Sliverkiss/workbuddy2api)**：成长任务逆向、设备指纹派生（`derive_id`）、调度器（`Scheduler`）与 `reasoning_content` 回填设计；
- **[L0NE-6/WorkBuddy-Daily](https://github.com/L0NE-6/WorkBuddy-Daily)**：国内版微信小程序专属事件指纹与动态专家深链任务模型；
- **[88lin/workbuddy-auto-signin](https://github.com/88lin/workbuddy-auto-signin)**：猫猫日常旅行与成长能量开盲盒（Buddy 盲盒）安全生命周期；
- **[linguo2625469/workbuddy2api-panel](https://github.com/linguo2625469/workbuddy2api-panel)**：国内版连登管家闭环逻辑与轻量对话活跃上报事件；
- **[misakano7545/workbuddy2api-panel](https://github.com/misakano7545/workbuddy2api-panel)**：Go/uTLS 桥接、语音兼容、Responses 历史回放及上游错误分类参考；
- **[Zhengyuuuui/workbuddy2api](https://github.com/Zhengyuuuui/workbuddy2api)**：国际版 11140 账号封禁识别、冷却规避与故障排查清单；
- **[yuanyuanyuan430/workbuddy2api-hub](https://github.com/yuanyuanyuan430/workbuddy2api-hub)**：国际版 EdgeOne CDN 证书错配排查与活跃上报优雅降级方案；
- **[CangShui/workbuddy-cliproxy-fix](https://github.com/CangShui/workbuddy-cliproxy-fix)** & **[lovingfish/workbuddy-cliproxy](https://github.com/lovingfish/workbuddy-cliproxy)**：早期客户端代理修复与网关通信原型；
- **[mmqz/cpa-multi-plugins](https://github.com/mmqz/cpa-multi-plugins)**：多插件管理与出站调度结构参考；
- **[rsfree/xhx2api](https://github.com/rsfree/xhx2api)**：商汤小浣熊（Raccoon）对话/生图协议、认证续期与 SSE 错误拦截参考；
- **[aimod-cc/Agent2API](https://github.com/aimod-cc/Agent2API)**：商汤小浣熊桌面端登录态扫描、可信设备绑定与积分账单参考；
- **[ardeyouxipianyi/workbuddy2api](https://github.com/ardeyouxipianyi/workbuddy2api)**：国内版早期分发包逆向分析与出站 User-Agent 规范；

### 工程化与生态基础
- **[aodianjun/workbuddy2api-hub](https://github.com/aodianjun/workbuddy2api-hub)**：OpenWrt 路由器打包配方（`.ipk` / `.apk`）与系统服务支持；
- **[YTjungle666/workbuddy2api-hub](https://github.com/YTjungle666/workbuddy2api-hub)**：社区维护的 Rust 后端与启动器重写分支，提供无 Python 运行时依赖的单文件静态二进制；
- **[astral-sh/python-build-standalone](https://github.com/astral-sh/python-build-standalone)**：Windows 便携版免安装精简独立 Python 运行时构建基石；
- **[deepseek-ai/deepseek-harness](https://github.com/deepseek-ai/deepseek-harness)**：DSH 客户端协议与提示词指纹清洗规避参考。

感谢所有向本项目提交 PR、反馈 Issue 与分享实测样本的社区贡献者！

---

## 九、免责声明 (Disclaimer)

本项目仅用于协议学习与个人开发测试，不提供任何商业服务或可用性担保。因使用非官方客户端产生的账号风控、限制或封禁由使用者自行承担，请优先使用官方客户端。

## ⭐ Star 趋势

<p align="center">
  <a href="https://star-history.com/#niyouqianma/workbuddy2api-hub&Date">
    <img src="https://api.star-history.com/svg?repos=niyouqianma/workbuddy2api-hub&type=Date" alt="Star History Chart" width="760">
  </a>
</p>
