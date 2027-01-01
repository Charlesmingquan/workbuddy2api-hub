# WorkBuddy2API-Hub — 多出口本地 API 网关中枢

**简体中文** | [English](README_EN.md)

> [!IMPORTANT]
> **项目说明**：本项目为原仓库 `ardeyouxipianyi/workbuddy2api-hub` 原作者继续开发与持续维护的后续版本。
>
> **官方交流群**：[https://t.me/wb2api_hub](https://t.me/wb2api_hub)
>
> **赞助与合作**：诚邀赞助本项目持续开发与维护，欢迎联系 [ardeyouxipianyi@gmail.com](mailto:ardeyouxipianyi@gmail.com)，或通过官方交流群联系。
>
> **凭证安全**：本网关在本地运行并仅从本地账号目录（源码新装 `data/accounts/`，便携/Docker 发行包 `accounts/`）读取用户导入的凭证，不包含任何第三方上传或隐蔽收集逻辑。如曾暴露到公网，请立即停止暴露并前往官方吊销授权。

> [!WARNING]
> **风险提示**：2026-10-23 起上游显著收紧非官方客户端拦截；本项目仅供协议学习与个人自用，请优先使用官方客户端，勿用主账号、勿共享或转售，使用导致的限流、风控或封禁由使用者自行承担。

<p align="center">
  <a href="https://github.com/niyouqianma/workbuddy2api-hub/releases"><img src="https://img.shields.io/badge/Release-v2.9.8-2496ED?style=flat-square" alt="Version 2.9.8"></a>
  <img src="https://img.shields.io/badge/Python-3.9+-blue.svg?style=flat-square" alt="Python">
  <img src="https://img.shields.io/badge/API-OpenAI_Compatible-412991?style=flat-square" alt="OpenAI API">
  <img src="https://img.shields.io/badge/Dual_Engine-Python_&_Go-0DBD8B?style=flat-square" alt="Dual Engine">
  <img src="https://img.shields.io/badge/License-MIT-green.svg?style=flat-square" alt="License">
</p>

## 合作伙伴

<a href="https://familypro.io/cn/products/gpt-top-up?invite=ZYADFVRD&utm_source=workbuddy2api-hub&promo=WBAH"><img width="1280" height="160" alt="FamilyPro GPT 代充" src="docs/images/familypro_banner.jpg" /></a>

FamilyPro｜稳定运营 3 年的 AI 会员购买优惠平台，提供 ChatGPT Plus 原账号直充，无需海外信用卡，支持支付宝支付，通常几分钟到账。充值失败全额退款，掉会员有质保。访问产品链接直接获取 95 折优惠（优惠码：`WBAH`）。

GPT代充直达链接：[访问FamilyPro官网](https://familypro.io/cn/products/gpt-top-up?invite=ZYADFVRD&utm_source=workbuddy2api-hub&promo=WBAH)

---

<a href="https://www.ipwo.net/?ref=githubworkbuddy2apihub"><img width="5120" height="601" alt="IPWO 住宅代理" src="https://github.com/user-attachments/assets/e74e1c0a-d60f-46df-ae2f-84cbfb796db2" /></a>

IPWO动态住宅代理免费测试，静态住宅代理低至9.9元/月/条，覆盖195+地区纯净代理资源。
支持 HTTP(S) 和 SOCKS5 协议、国家与城市级定位及灵活会话设置，可为 AI API 网关、多账号管理和跨区域网络访问提供代理支持。优惠码：`0204`

注册地址：https://www.ipwo.net/?ref=githubworkbuddy2apihub

---

<a href="https://proxylane.dev/go/wb2api-gh"><img width="2560" height="320" alt="ProxyLane 住宅代理" src="https://github.com/niyouqianma/workbuddy2api-hub/releases/download/v2.8.0/proxylane_workbuddy2api_2560x320.png" /></a>

ProxyLane：原生静态 ISP 和动态住宅代理，支持 HTTP 和 SOCKS5，可以给每个账号的代理槽配一个固定 IP。98.7%的住宅 IP 经 Scamalytics 评定为低风险。群友首单输入优惠码 `WB2API30` 享 7 折，静态ISP、住宅、手机代理都适用。

注册地址：https://proxylane.dev/go/wb2api-gh

## 核心特性

- **四出口统一接口**：聚合 WorkBuddy（国际版 / 国内版）、CodeArts 与小浣熊（Raccoon），提供标准 OpenAI Chat / Responses（及可选 Anthropic Messages）接口，适配 Codex、Claude Code、NextChat 等客户端。
- **开箱即用与多端部署**：提供 Windows 便携版、Docker / NAS（群晖 / 飞牛 / 绿联）一键部署与源码运行，内置 Python / Go 双内核可随时切换。
- **多账号池与出口隔离**：支持浏览器 OAuth 导入、每账号独立 HTTP/SOCKS5 代理槽、设备指纹隔离、配额轮转与自动故障转移。
- **自动化福利与签到**：内置国内版成长任务与运营福利、国际版每日签到、CodeArts 自动签到；需真人操作的手机端/关注/公益任务只提示、不伪造。
- **可视化看板与 Key 分发**：实时请求与积分透视、多 API Key 权限分发（出口/模型/账号白名单）与额度护栏。
- **一键工作台启动**：Windows 下 `start-workbuddy-all.bat` 会先通过 `--probe-only` 探测已有健康实例，未运行时再拉起网关并打开工作台，避免重复启动。

> ⚡ **100% Vibe Coding**：由人类开发者提出架构与业务方向，AI 协同完成协议分析、调度与界面实现。提交贡献请先阅读 [`CONTRIBUTING.md`](CONTRIBUTING.md)。

---

## 一、快速启动

### 1. 本机便携版（推荐）

从 [Releases](https://github.com/niyouqianma/workbuddy2api-hub/releases/latest) 下载 `WorkBuddy2API-windows-x64-v*.zip`（Windows 整理版，解压双击 `WorkBuddy2API.exe`）或常规压缩包：

- **Windows**：双击 `start-wb-proxy.bat`（静默后台 + 日志窗口）或 `start-wb-proxy-visible.bat`（前台控制台）
- **macOS / Linux**：运行 `./start-wb-proxy.sh [端口]`（默认 `8788`，需 Python 3.9+）
- **局域网共享**：运行 `start-wb-proxy-lan.bat` / `./start-wb-proxy-lan.sh`（自动生成 API Key）
- **管理面板**：`http://127.0.0.1:8788/`（默认密码 `admin`，登录后请及时修改）· **API 地址**：`http://127.0.0.1:8788/v1`

### 2. Docker / NAS 部署

**一键脚本**：

```bash
# 直连 GitHub：
curl -fsSL https://raw.githubusercontent.com/niyouqianma/workbuddy2api-hub/main/quick-deploy.sh | bash

# 国内网络 / NAS 加速：
curl -fsSL https://gh-proxy.com/https://raw.githubusercontent.com/niyouqianma/workbuddy2api-hub/main/quick-deploy.sh | sudo bash
```

> 公网反代部署请在管道前指定 `WB_DEPLOY_MODE=public bash`，并搭配 Nginx / Caddy / Cloudflare Tunnel 启用 HTTPS。

**Docker Compose（示例）**：

```yaml
services:
  wb-proxy:
    image: ghcr.io/niyouqianma/workbuddy2api-hub:latest
    container_name: wb-proxy
    restart: unless-stopped
    ports:
      - "8788:8788"
    environment:
      - PORT=8788
      - TZ=Asia/Shanghai
    volumes:
      - ./accounts:/app/accounts
      - ./usage:/app/usage
```

更新镜像：`docker compose pull && docker compose up -d --force-recreate`。群晖 / 飞牛 / 绿联 NAS 权限与部署细节见 **[docs/NAS-DOCKER.md](docs/NAS-DOCKER.md)**。

### 3. 从源码运行

```bash
python -X utf8 backend/wb_proxy.py --port 8788
```

- 源码新装默认把数据写入 `data/accounts/` 与 `data/usage/`（已有根目录 `accounts/`、`usage/` 会自动沿用，注意不要同时在两处保留两套数据）。
- 若需在源码环境体验 Go 内核，可先构建二进制再用统一入口启动：`go -C gateway build -buildvcs=false -o ../bin/wb-gateway ./cmd/wb-gateway && python3 -X utf8 backend/wb_upgrade.py`（Windows 输出 `../bin/wb-gateway.exe` 并运行 `start-go-panel.bat`）。

---

## 二、双内核与回退

本项目**同时维护两套内核**，首次进入新版面板会弹出统一向导供确认，之后可在「设置 → 网关内核」随时切换（两者共用账号、配置与 SQLite 账本）：

| 内核 | 定位 | 存储与特性 |
| --- | --- | --- |
| **Python 经典内核（稳定 · 推荐）** | 新装默认，成熟稳定、兼容性最佳 | 支持 JSONL 与 SQLite；支持智能多进程计算池与 SQLite 并发分组提交 |
| **Go 原生内核（性能好）** | 低内存、高并发 | 需使用 SQLite 账本（向导自动备份并核对转换）；仍可能存在少量 Bug，稳定性不如 Python，支持随时切回 |

### 内核切换与回退（v2.6.1 / v2.4.1）

- **方案一：保留当前版本，切回 Python（首选）**：在「设置 → 网关内核」切换为 Python 并按提示重启（Go 切回 Python 会等待在途请求结束后平滑重启，共用全部账号、配置与 SQLite 账本）。若面板无法打开，可设置环境变量 `WB_GATEWAY_ENGINE=python` 并重启（Docker 写入 `environment` 后重建容器；日后想恢复面板自由切换需移除该变量）。
- **方案二：停服备份后回退旧版**：先停服并完整备份数据目录（或先在「设置 → 系统与维护 → 数据备份与恢复」导出完整 ZIP），再按原有账本选择：
  - 保留 SQLite 账本优先回退 **[v2.6.1](https://github.com/niyouqianma/workbuddy2api-hub/releases/tag/v2.6.1)**（Docker 镜像 `ghcr.io/niyouqianma/workbuddy2api-hub:v2.6.1`）；
  - 仅保留旧版 JSONL 备份时可选 **[v2.4.1](https://github.com/niyouqianma/workbuddy2api-hub/releases/tag/v2.4.1)**（Docker 镜像 `ghcr.io/niyouqianma/workbuddy2api-hub:v2.4.1`）。

<details>
<summary>查看 Windows / Docker 回退步骤</summary>

- **Windows 便携版**：暂停使用并完整备份 `accounts/` 与 `usage/`（整理版为 `data/`）→ 下载对应旧版压缩包解压到**新目录**（勿直接覆盖当前目录）→ 将对应账本时期的备份放入旧包目录后运行 `start-wb-proxy.bat`。
- **Docker / NAS**：先备份 Compose 文件与挂载卷，将镜像固定为 `:v2.6.1` 或 `:v2.4.1`，移除仅 Go 内核使用的参数并确保挂载的是对应旧版数据的副本（**切勿执行 `docker compose down -v`**，也不要让旧版直写新版账本），然后更新启动：

```bash
docker compose pull wb-proxy
docker compose up -d --no-build wb-proxy
docker compose logs --tail=50 wb-proxy
```

</details>

---

## 三、出口接入与客户端配置

### 1. 账号与多出口管理

- **WorkBuddy（国际版 / 国内版）**：看板点「+ 添加账号 (OAuth)」浏览器登录入库，支持按账号绑定独立代理槽（HTTP / SOCKS5）。
- **CodeArts / 小浣熊（Raccoon）**：在「设置 → 接入」开启开关后切到对应顶部视图导入；CodeArts 按 `/v1/models?realm=codearts` 返回的精确 ID 调用；小浣熊支持浏览器 OAuth、`auth.json` 扫描导入、Chat/Responses/Messages 对话及 `raccoon-image-gen` 生图/改图。
- **多 API Key 权限**：在「设置 → API Key」可限制单个 Key 允许访问的出口、模型通配符（如 `deepseek*`）、指定账号及日/累计/并发上限。

### 2. 客户端连接

- **Base URL**：`http://127.0.0.1:8788/v1`（局域网用 `<局域网IP>`）
- **Codex CLI（Responses）**：设置 `OPENAI_BASE_URL="http://127.0.0.1:8788/v1"` 与 `OPENAI_API_KEY`
- **Claude Code（Messages）**：网关开启 `WB_ENABLE_ANTHROPIC_MESSAGES=1` 后，设置 `ANTHROPIC_BASE_URL="http://127.0.0.1:8788"` 与 `ANTHROPIC_API_KEY`
- **Claude Desktop 映射与推理档位**：`claude-*` 前缀映射及 `xhigh` / `ultra` 档位归一化详情见 **[docs/CLAUDE-DIRECT-AND-EFFORT.md](docs/CLAUDE-DIRECT-AND-EFFORT.md)**

### 3. 主要 API 端点

| 能力 | 方法 | 路径 | 说明 |
| --- | --- | --- | --- |
| 聊天补全 / Responses | `POST` | `/v1/chat/completions` · `/v1/responses` | OpenAI 标准对话与 Codex Responses |
| Anthropic Messages | `POST` | `/v1/messages` | 实验性 Messages 适配（需环境变量开启） |
| 模型目录 / 健康检查 | `GET` | `/v1/models` · `/health` · `/health/live` | 模型清单、号池就绪度与轻量存活探针 |
| 媒体与语音 | `POST`/`GET` | `/v1/images/*` · `/v1/videos/*` · `/v1/audio/*` | 生图/改图/去水印、异步生视频、TTS/ASR |
| 文本嵌入 / MCP | `POST` | `/v1/embeddings` · `/mcp` | `bge-m3` 向量与 MCP 2025-06-18 工具集 |
| 外部 OAuth 授权入池 | `POST`/`GET` | `/v1/accounts/authorize` · `/v1/accounts` | 按 `realm=cn\|intl` 发起浏览器授权与查号 |

---

## 四、常用环境变量

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `PORT` | `8788` | 监听端口 |
| `API_KEY` | 自动生成 | 初始推理 Key（面板配置多 Key 后由面板接管） |
| `WB_GATEWAY_ENGINE` | 留空 | `python` 或 `go`；显式设置将锁定面板内核切换 |
| `WB_DEPLOY_MODE` | `lan` | `quick-deploy.sh` 部署模式：`lan` / `local` / `public` |
| `WB_TLS_FINGERPRINT` | `auto` | 出站 TLS：`auto`（优先 Go/uTLS 桥，失败自动回退 Python）/`python`/`node` |
| `WB_CREDIT_AUTO_SYNC` | `0` | 设为 `1` 开启请求后活跃账号余额防抖刷新（估值为 `≈` 标记） |
| `WB_ENABLE_ANTHROPIC_MESSAGES` | `0` | 设为 `1` 开启实验性 `/v1/messages` 协议转换 |
| `WB_MAX_PAYLOAD_BYTES` | `16777216` | 单次请求体上限（字节，1–256 MB） |
| `WB_CHAT_SLOT_WAIT` | `30` | 并发槽位排队等待秒数，超时返回 429 |
| `WB_PANEL_LOOPBACK_OPEN` | `0` | 设为 `1` 允许本机回环免密看面板（反代/共享主机勿开） |

<details>
<summary>进阶环境变量、TLS 桥边界与常见排查</summary>

- **Go 战略与流量策略**（均可在「设置 → 网关内核」可视化配置，环境变量优先）：`WB_GO_AUTO_ROUTE`、`WB_GO_AUTO_TRIM`、`WB_GO_CONTEXT_GUARD`、`WB_GO_RETRY_TRANSIENT`。
- **协议与账本**：`WB_USAGE_ROTATE_BYTES`（默认 `8388608`）、`WB_CLAUDE_ALIASES_ENABLED` / `WB_CLAUDE_ALIASES`、`WB_EFFORT_ALIASES_ENABLED` / `WB_EFFORT_ALIASES`、`WB_BACKGROUND_MODEL_TARGET`、`WB_SANITIZE_LOOSE_BILLING`、`WB_MSGSTAT_SHARDS`、`WB_MSGSTAT_DAILY_SALT`、`WB_PROXY_CATALOG_REMOTE`、`WB_CA_BUNDLE`、`WB_CN_CHAT_UPSTREAM`、`WB_IDENTITY_OS` / `WB_IDENTITY_ARCH` / `WB_IDENTITY_NODE_VERSION`。
- **TLS 桥细节**：各路径头顺序与桥隔离说明见 [`docs/OUTBOUND-HEADER-AUDIT.md`](docs/OUTBOUND-HEADER-AUDIT.md)；`WB_BRIDGE_RECOVERY=0` 可关闭桥异常退出自动退避恢复。
- **故障排查**：遇到 `400 / 11-128` 请按 [`docs/TROUBLESHOOTING-11-128.md`](docs/TROUBLESHOOTING-11-128.md) 抓取最小对照样本；遇到 `invalid_grant` / `refresh token revoked` 通常是多实例或与官方客户端同时刷新一次性 `refresh_token` 所致，在看板重新扫码登录即可。

</details>

---

## 五、测试与更新日志

```bash
export PYTHONPATH=backend   # PowerShell: $env:PYTHONPATH = "backend"
python -X utf8 tests/run_all.py
```

- 436 个套件：325 个 Python + 111 个 JS（`node` 须在 `PATH` 上）。
- 完整版本更新历史请参阅 [**docs/CHANGELOG.md**](https://github.com/niyouqianma/workbuddy2api-hub/blob/main/docs/CHANGELOG.md)。

---

### v2.9.8

- **`v2.7.9` 经典画像一键开关（`upstream.client_platform = "legacy_279"`，覆盖 CN 桌面端 + CN CLI，Python + Go + UI）**：保留新版全部功能同时将 CN 桌面端还原为 `5.11.3 / CLI 2.176.0`、将 CN `product=cli` 还原为 `CLI/2.168.2 / SDK 6.25.0`，统一走 `copilot.tencent.com`、省略 `extra_vars` / `X-Device-Token` / `X-Device-Token-Error`（桌面端同时省略 `cache_retention` 与 gzip，CLI 保留 `cache_retention: "long"` 与 gzip）；并修复 Linux `5.11.8` 模式下 `harnessVersion` 写成 `2.185.0` 的不一致（统一为 `2.176.0`）。
- **One-click `v2.7.9` classic profile (`upstream.client_platform = "legacy_279"`, CN desktop + CN CLI, Python + Go + UI)**: Restores CN desktop (`5.11.3 / CLI 2.176.0`) and CN CLI (`CLI/2.168.2 / SDK 6.25.0`) to `v2.7.9` wire identity over `copilot.tencent.com`, omitting `extra_vars`, `X-Device-Token`, and `X-Device-Token-Error` (desktop also omits `cache_retention` & gzip; CLI keeps both). Also fixes CN Linux `5.11.8` `harnessVersion` (`2.185.0` → `2.176.0`).
- **CN 设备令牌严格门禁（`upstream.device_token_strict`，解决 #306，默认关闭）**：开启后若普通 CN 账号缺少 `X-Device-Token` 或推送令牌过期超过 300s，在出站前返回 HTTP `503` 且不冷却账号；自动豁免 `legacy_279`、`linux`、`intl`、企业号与静态 API Key。
- **Opt-in strict CN `X-Device-Token` gate (`upstream.device_token_strict`, fixes #306, default off)**: Returns HTTP `503` without cooling the account when a normal CN account lacks `X-Device-Token` or has a stale (>300s) pushed token; exempts `legacy_279`, `linux`, `intl`, enterprise accounts, and static API keys.
- **`/v1/models` 补充免费/倍率元数据 + 可选名称标倍率（解决 #310，Python + Go + UI）**：常驻返回 `is_free` / `isFree`、`price_factor` / `priceFactor`，并新增默认关闭的 `model_name_price_tag` 开关（开启后在 `name` 末尾追加 `(免费)` / `(×0.21)`）。
- **`/v1/models` free/price metadata & opt-in name tag (fixes #310, Python + Go + UI)**: Always emits `is_free`/`isFree` and `price_factor`/`priceFactor`, plus an opt-in `model_name_price_tag` toggle appending `(免费)` / `(×0.21)` to `name`.
- **账号校验能力 5 件套（整合 PR #304，Python + Go 续期对齐 + 面板）**：新增 `refreshExpiresAt` 跟踪与本地过期预检、`/v2/plugin/account(s)` 上游账号信息校验与 `POST /accounts/validate`、设备码登录 `/v2/plugin/device/auth/code`、Web 会话 Cookie（`wb_web_session.py`，0600 存储、排除备份），以及 `workbuddy-desktop.*.info` 备份导入；新增 `tests/_test_account_validation_extra.py` 与 Go `account_validation_test.go`。
- **Account validation 5-pack (PR #304, Python + Go refresh parity + panel)**: Adds `refreshExpiresAt` tracking with local expiry pre-checks, upstream validation via `/v2/plugin/account(s)` and `POST /accounts/validate`, device-code login via `/v2/plugin/device/auth/code`, Web session cookies in `wb_web_session.py` (0600 store, excluded from backups), and `workbuddy-desktop.*.info` backup glob import.
- **慢速模式新增可选子模式「一账号一会话」（`slow_mode.spread_sessions`，整合 PR #309，默认关闭）**：默认保持原有「单账号锁定排队等待」不变；开启后首选账号满载时将新会话分流至下一个空闲健康账号并保留会话亲和性，仅全部可用账号占满时才排队等待/报繁忙。
- **Optional Slow Mode `spread_sessions` sub-mode (PR #309, default off)**: Preserves single-account-lock queueing by default; when enabled, overflows new sessions to free healthy peers while keeping session affinity and waiting only when all usable accounts are full.
- **测试**：全套 **435 个套件（324 Python + 111 JS）** 与 Go 4/4 包全量测试全部通过。

### v2.9.7

- **API Key 三档号池隔离（`pool_scope`: `""` / `"media"` / `"all"`，Python + Go + 面板 UI）**：默认 `""` 仅返回聊天模型；`"media"` 仅返回对应渠道媒体模型、生图/生视频强制路由至媒体池账号并拒绝聊天路由（403）；`"all"` 合并返回聊天与媒体模型，方便无限画布等单 Key 场景；新增 `tests/_test_api_key_pool_scope.py`、`tests/_test_api_key_pool_scope_ui.js` 与 Go `key_pool_scope_test.go`。
- **3-tier API key `pool_scope` (`""` / `"media"` / `"all"`, Python + Go + UI)**: Default `""` returns chat models only; `"media"` exposes only the realm's media models, strictly routes image/video calls to media-pool accounts, and rejects chat routes with 403; `"all"` merges chat and media models for single-key infinite-canvas setups (`_test_api_key_pool_scope.py`, `_test_api_key_pool_scope_ui.js`, `key_pool_scope_test.go`).
- **推理直连分流（`upstream.inference_direct`，Python + Go + 面板 UI）**：新增 `upstream.inference_direct` 开关（默认关闭），开启后聊天/媒体推理请求直连上游降延迟，登录/刷新/签到/积分等账号任务仍走账号绑定代理槽；新增 `gateway/cmd/wb-gateway/inference_direct_test.go`。
- **Direct inference routing (`upstream.inference_direct`, Python + Go + UI)**: Adds opt-in `upstream.inference_direct` (default off) to send chat/media inference traffic directly upstream for lower latency while keeping login/refresh/check-in/credit account tasks on the account's bound proxy slot (`inference_direct_test.go`).
- **Linux `5.11.8` 模式登录与目录请求头全链路对齐**：修复开启 `cn_linux` 时 `poll_login` 与 `/v3/config` 目录拉取仍混用 Windows `5.13.2` UA 或重发 `X-Device-Token` 的问题，确保登录、换令牌、目录刷新与对话全程身份一致。
- **Linux `5.11.8` login & catalog header alignment**: Fixes `poll_login` and `/v3/config` catalog fetches leaking Windows `5.13.2` UA or `X-Device-Token` when `cn_linux` is enabled so login, token exchange, catalog refresh, and chat share a single consistent identity.
- **后台 `/v3/config` 目录刷新 401/12153 隔离与候选轮换**：新增 `AccountPool.representative_candidates` 最多顺延尝试 5 个候选账号，对确认吊销（`12153` / `revoked`）标 `token_expired` 落盘隔离，对瞬时 401 使用 300 秒目录级跳过缓存避免空刷死号且不影响健康聊天调度；新增 `tests/_test_linux_login_catalog_and_inference_direct.py`。
- **Background `/v3/config` 401/12153 isolation & candidate rotation**: Adds `AccountPool.representative_candidates` (up to 5 candidates), persists `token_expired` on confirmed revocation (`12153` / `revoked`), and places transient 401 accounts into a 300s catalog-only skip cache without harming healthy chat routing (`_test_linux_login_catalog_and_inference_direct.py`).
- **上下文窗口与最大输出可配置 + camelCase 字段（整合 PR #302，修复 #299）**：Python + Go `/v1/models` 补齐 `maxInputTokens` / `maxOutputTokens` 与 `context_length_default` / `max_output_tokens_default`；新增 `context_window_cap`、`context_window_overrides`、`max_output_overrides` 设置与模型清单下拉切换，并修正模型来源横幅压缩问题。
- **Configurable context window / max output & camelCase fields (PR #302, fixes #299)**: Adds `maxInputTokens` / `maxOutputTokens` and `*_default` fields across Python and Go `/v1/models`, adds `context_window_cap` / `context_window_overrides` / `max_output_overrides` with model-list dropdown selectors, and fixes squeezed non-API source banners.
- **Go 内核放行 Hermes 消息级 `token_count` 提示字段（修复 #298）**：在 `deep_protocol.go` 的 `protocolChatMessageHints` 中按数值校验放行且不转发上游，解决 Hermes 工具调用后下一轮 400 中断问题。
- **Allow numeric Hermes `token_count` message hint in Go gateway (fixes #298)**: Adds `"token_count": protocolIsNumber` to `protocolChatMessageHints` (validated locally and never forwarded upstream) so Hermes tool-call histories stop failing with HTTP 400.
- **网页工具 follow-up 路由透传 & 路由统计 GET 入口（整合 PR #300 + #295）**：`follow_up_with_tool_results()` 补齐 `allowed_models` / `routing_order` 参数防按 Key 路由触发 502；补齐 `GET /settings/routing/stats` 路由修复 24 小时统计 404。
- **Web-tool follow-up routing passthrough & `GET /settings/routing/stats` (PR #300 + #295)**: Forwards `allowed_models` / `routing_order` in `follow_up_with_tool_results()` to prevent HTTP 502 on per-key routing, and registers `GET /settings/routing/stats` to fix 404 in the Routing dashboard.
- **慢速模式排队超时与动态代理换 IP 健康状态同步（整合 PR #296 + #297）**：Python 慢速模式排队改用 `CHAT_SLOT_WAIT_SECONDS`（默认 30s）并在锁定号失效时立即重选，CodeArts / 小浣熊复用锁定号校验 `has_model()`；API 动态代理换 IP / 改提取链接清除旧出口 `health_*` 并增加 CAS 防陈旧结果回写。
- **Slow-mode queueing & API proxy health sync (PR #296 + #297)**: Classic Slow Mode now waits up to `CHAT_SLOT_WAIT_SECONDS` (30s default) and repicks immediately if the locked account becomes unready, while CodeArts/Raccoon check `has_model()` on pinned reuse; API-extracted dynamic proxies clear stale `health_*` on IP/URL change with CAS guards against late probe/refresh writes.
- **测试**：全套 **434 个套件（323 Python + 111 JS）** 与 Go 4/4 包测试全部通过。

### v2.9.6

- **慢速模式 + 临期账号优先（Python + Go + 面板 UI）**：新增 `slow_mode` 设置，支持按渠道（`cn` / `intl` / `codearts` / `raccoon`）锁定单健康账号、单连接、并发上限 `≤ 2`，繁忙时排队等待不拉起第二个号（且不阻塞其他渠道）；仅在当前账号触发限流/冷却/额度耗尽/401/不可用时才顺延切换；可选 `prefer_expiring`（选号/切号优先积分最早到期账号）；新增 `tests/_test_slow_mode.py`、`tests/_test_slow_mode_ui.js` 与 Go `slow_mode_test.go`。
- **Per-channel Slow Mode & expiring-first selection (Python + Go + UI)**: Adds `slow_mode` to lock selected realms (`cn` / `intl` / `codearts` / `raccoon`) to a single healthy account with concurrency `≤ 2` and a single upstream connection, queueing without waking a second account and switching only on limit/cooldown/quota/401/error; optional `prefer_expiring` picks the soonest-expiring credits account first on start/switch (`_test_slow_mode.py`, `_test_slow_mode_ui.js`, `slow_mode_test.go`).
- **代理槽定时健康探活与故障自动转移（#288）**：新增纯标准库 `backend/wb_proxy_health.py`（已登记 `release/portable.txt`）与 `proxy_health` 设置，支持定时探活、连续失败阈值标为「异常」并自动按策略（`none` / `other_slot` / `other_slot_or_direct` / `direct`）切换出口、恢复后自动切回原槽；新增 `POST /proxy/slots/health-check` 与面板探活条；新增 `tests/_test_proxy_health_failover.py`。
- **Proxy slot health check & automatic failover (#288)**: Adds `backend/wb_proxy_health.py` and `proxy_health` settings for periodic probing, consecutive-failure `unhealthy` marking, automatic failover (`none` / `other_slot` / `other_slot_or_direct` / `direct`), automatic recovery back to the bound slot, `POST /proxy/slots/health-check`, and panel controls (`_test_proxy_health_failover.py`).
- **OAuth 登录防 12153 与并发加固（整合 PR #289 + #290）**：未开启 `session_heartbeat` 时 `auth/state` 不再发送桌面在线设备头（`X-Device-Id` / `X-Channel-Device-Id` / `X-Device-Name`）；`poll_login` 换 token 显式 `retries=1`、入池后立即 `pop(state)` 避免慢签到期间重复消费；目录模式缺 `default.txt` 时登录借用 30 分钟内新鲜 `<uid>.txt`；前端 `pollLogin` 增加 60s 窗口去重与代际标记防竞态。
- **OAuth login 12153 & concurrency hardening (PR #289 + #290)**: Gates desktop presence headers on `auth/state` behind `session_heartbeat.enabled`; enforces `retries=1` and early `pop(state)` before slow check-in in `poll_login`; adds directory-mode login token fallback; adds 60s in-flight deduplication and stale-response guard in frontend `pollLogin`.
- **路由调度中心（整合 PR #291）**：新增 `backend/wb_routing_order.py` 与 Go 侧 `realmFirst` 支持，允许全局或按 Key 自定义 `model_fallback` 与 `realm_fallback` 优先级顺序，提供只读试算 `POST /settings/routing/preview`、24h 统计与一级「路由调度」页面。
- **Routing control center (PR #291)**: Adds `backend/wb_routing_order.py` and Go `realmFirst` support for configurable global/per-key `model_fallback` vs `realm_fallback` ordering with preview API, 24h stats, and a top-level Routing page.
- **设置页主题/布局一致与动态计数（整合 PR #292）**：传统与新版 `next` 布局的 `data-cat` / `data-settings-group` 严格统一，移除写死数字改为动态统计，并补充 `CONTRIBUTING.md` 硬性约束与 `tests/_test_settings_theme_parity.js`。
- **Settings theme parity & dynamic counts (PR #292)**: Aligns `data-cat` and `data-settings-group` across classic and `next` layouts, replaces hardcoded badge/summary counts with dynamic `wbSyncSettingsCounts()`, and adds `_test_settings_theme_parity.js`.
- **测试**：全套 **431 个套件（321 Python + 110 JS）** 与 Go 4/4 包测试全部通过。

### v2.9.5

- **原生 API 提取型动态代理槽**：新增纯标准库 `backend/wb_proxy_api.py`（已登记 `release/portable.txt`），代理槽可直接粘贴 91HTTP / JSON / 文本列表提取链接并自动切换为「API 动态」模式；支持保存自动首提、一键「换 IP」、按 TTL 定时续期（空闲未绑定槽位跳过自动刷新避免消耗额度）、HTTP 407 / 连接故障异步轮换（15s 冷却）、失败退避保留旧 IP、默认隐藏敏感参数与提取代理密码，并兼容 Go 网关（未提取前不回退直连）；新增 `tests/_test_proxy_api_slots.py`、`tests/_test_proxy_api_ui.js` 与 Go `TestDiskAccountsApiDynamicProxySlot`。
- **Native API-extracted dynamic proxy slots**: Adds stdlib `backend/wb_proxy_api.py` (registered in `release/portable.txt`) so proxy slots accept extraction URLs (91HTTP / JSON / text lists) directly with auto-detection on paste, auto-extraction on save, one-click Rotate IP, TTL refresh (skipping idle unbound slots to preserve quota), HTTP 407 / transport error auto-rotation (15s cooldown), backoff preserving the last good IP, secret masking for both API params and extracted credentials, and Go gateway compatibility without direct fallback (`_test_proxy_api_slots.py`, `_test_proxy_api_ui.js`, `TestDiskAccountsApiDynamicProxySlot`).
- **P0 积分单位与切片包记账修复**：`wb_accounts.py` 与 Go `disk_settings_schedule.go` 支持积分单位识别与 NaN/Inf/负数清洗，CN 详细/回退路径按 `AccountId` 去重，将非积分包（如 `point`）移出 credits 总额并归入 `resource_points_remain`，暴露 `daily_slice_packages` 且到期计算跳过非积分包；新增 `tests/_test_credit_unit_and_slice_packages.py`。
- **P0 credit unit & slice-package accounting**: Adds unit-aware parsing and NaN/Inf/negative clamping across `wb_accounts.py` and Go `disk_settings_schedule.go`, deduplicates CN packages by `AccountId`, excludes non-credit packages (e.g. `point`) from credit totals into `resource_points_remain`, exposes `daily_slice_packages`, and skips non-credit packages in expiry calculations (`_test_credit_unit_and_slice_packages.py`).
- **P1 稳定性、调度与协议对齐**：SQLite 锁超时统一提升至 30s；签到安全封禁持久化至北京时间次日零点；刷新非吊销指数退避（60→960s）与在途成功时间戳防回写；注销/吊销持有保护与 active desktop client UID 跳过；登录限流与紧急账号优先调度；全模型工具 schema 内联、DSML `string="false"` 解码、`<thinking>` 流式拆分与 reasoning echo 清理、`11128` 消毒、`11153` 末尾工具消息修复、正常流终止 `[DONE]` 修正；Go 限制持有返回 429 + `Retry-After` 且裸 500 不误记冷却；CN Linux 身份与 `www.workbuddy.cn` 端点对齐。
- **P1 resilience, scheduler & protocol parity**: Raises SQLite lock timeouts to 30s; persists Beijing-midnight check-in security blocks; adds refresh exponential backoff (60→960s) and stale in-flight write-back guards; honors revocation wave holds and active desktop client UID skip; adds login rate limiting and urgent scheduler priority; enables inline tool schemas for all models, DSML `string="false"` decoding, streaming `<thinking>` splitting & echo stripping, `11128` sanitization, `11153` trailing-tool repair, and SSE `[DONE]` fixes; returns 429 + `Retry-After` on Go restriction holds without blaming bare 500s; aligns CN Linux identity and `www.workbuddy.cn` endpoints.
- **测试**：全套 **425 个套件（318 Python + 107 JS）** 与 Go 4/4 包测试全部通过。

### v2.9.4

- **账号表表头多选筛选（WPS / Excel 风格）**：WorkBuddy（`档位 / 标签 / 调用 / 状态 / 任务 / 活动 / 出口`）、CodeArts（`状态 / 出口 / 签到`）与小浣熊（`标签 / 状态 / 活动 / 出口`）三张账号表支持表头漏斗多选筛选（列内 OR、跨列 AND、联动计数、保留 0 命中已选项、搜索/全选/反选/清空/仅选），点击漏斗不触发排序，状态与 `th.textContent` 保持干净；新增 `tests/_test_account_col_filter.js`。
- **WPS/Excel-style column-header multi-select filters on account tables**: Adds funnel multi-select filtering across WorkBuddy (`档位 / 标签 / 调用 / 状态 / 任务 / 活动 / 出口`), CodeArts (`状态 / 出口 / 签到`), and Raccoon (`标签 / 状态 / 活动 / 出口`) with within-column OR, cross-column AND, cross-filtered counts, search/invert/select-all/only actions, and sort-click guards (`tests/_test_account_col_filter.js`).
- **Go 网关按账号 UID 隔离上游 TCP/TLS 连接池**：新增 LRU `accountTransportPool`（上限 256 槽，单号 `MaxIdleConns=16` / `MaxIdleConnsPerHost=6`），覆盖聊天、媒体与 Provider 上游调用，避免多账号在直连或同代理槽下复用同一条 TLS keep-alive 连接，传输故障仅清理故障号空闲连接；新增 `gateway/cmd/wb-gateway/account_transport_pool_test.go`。
- **Per-account Go upstream TCP/TLS connection pool isolation**: Adds an LRU `accountTransportPool` (max 256 slots, `MaxIdleConns=16` / `MaxIdleConnsPerHost=6`) across chat, media, and provider calls to prevent cross-account keep-alive reuse and isolate transport failures to the affected account (`account_transport_pool_test.go`).
- **修复桌面指纹旧版本与统一硬件参数硬编码**：`backend/wb_fingerprint.py` 移除硬编码 `5.8.4` 与全池统一的 `10.0.26220` / `20 核 24G`，改为同步当前出站版本并按账号 UID 确定性派生 Windows / macOS / Linux 系统与硬件规格（`wb_tasks.py` 同步接入）；新增 `tests/_test_fingerprint_and_linux_platform.py`。
- **Deterministic per-UID desktop hardware/OS fingerprint profiles**: Replaces hardcoded `5.8.4` and uniform `10.0.26220` / `20 cores / 24 GB` in `backend/wb_fingerprint.py` with synced outbound versions and deterministic per-UID profiles across Windows/macOS/Linux (`wb_tasks.py` updated, `tests/_test_fingerprint_and_linux_platform.py`).
- **实验性 CN Linux `5.11.8` 出站身份（默认关闭，仅 CN 桌面端）**：新增 `upstream.client_platform`（`""` 默认 Windows / `"linux"` Linux 5.11.8，支持 `WB_CN_CLIENT_PLATFORM` 覆盖），Python 与 Go 双内核同步支持 5.11.8 / CLI `2.176.0` / SDK `6.25.0` / 进程级 UUIDv7 `acp-connection-id` / 4 成员 `baggage`，对话与媒体请求改发 64 字符官方报错原文 `X-Device-Token-Error` 且不发 `X-Device-Token`（刷新同时省略两头），国际版 / CLI / VSCode 不受影响；设置页「出站身份版本号」卡片内新增紧凑切换按钮。
- **Experimental CN Linux `5.11.8` outbound client platform (default off, CN desktop only)**: Adds `upstream.client_platform` (`""` / `"linux"`, env `WB_CN_CLIENT_PLATFORM`) across Python and Go with Linux 5.11.8 headers, process-level UUIDv7 `acp-connection-id`, 4-member `baggage`, and `X-Device-Token-Error` (omitting `X-Device-Token`, and omitting both on refresh), scoped strictly to CN desktop, plus compact toggle buttons inside Settings → "出站身份版本号".
- **流式 `tool_calls` 省略空 `function.name`（整合 PR #276 + Go 对齐）**：Python `wb_classic_content.py::_clean_chunk_obj` 与 Go `native_chat.go::cleanChatDelta` 仅删除 `delta.tool_calls[].function.name == ""` 的空占位字段，保留有效工具名、索引、ID 与参数分片。
- **Omit empty `function.name` in streaming `tool_calls` deltas (integrates PR #276 + Go parity)**: Drops only blank placeholder `function.name == ""` fields in both Python (`_clean_chunk_obj`) and Go (`cleanChatDelta`) while preserving valid names, IDs, indices, and argument fragments.
- **防止旋转 `refresh_token` 响应丢失后重放并合并并发续期（整合 PR #277）**：Python 刷新区分「确认尚未发送（`RefreshNotSent`）」与「发出后响应丢失 / 5xx / 重定向 / 残缺回包（`_RefreshUncertain`）」，未知结果按 `uncertainRefreshDigest` 落盘跨重启保护且保留未过期 `accessToken`；`Account.refresh()` 与各刷新入口统一 `RLock` + `prepare_refresh()` 单飞合并；新增 `tests/_test_refresh_coordination.py`、Go `refresh_contract_test.go` 与 `docs/REFRESH-ENGINE-PARITY.md`。
- **Refresh token replay protection & concurrent single-flight coordination (integrates PR #277)**: Separates proven pre-send faults (`RefreshNotSent`) from ambiguous post-send failures (`_RefreshUncertain` persisted via `uncertainRefreshDigest`), enforces `Connection: close` / no-redirect on refresh exchanges, unifies concurrent refresh callers via `RLock` + `prepare_refresh()`, and adds `tests/_test_refresh_coordination.py`, `refresh_contract_test.go`, and `docs/REFRESH-ENGINE-PARITY.md`.

### v2.9.3

- **Windows 本机可选官方 `turing-sdk` 自动供给器（默认关闭）**：新增 `backend/wb_device_token_feeder.py` 与设置组 `device_token_feeder`，支持自动探测本机最高版本 `domestic` 官方 SDK 并通过同目录 `WorkBuddy-app.exe`（`ELECTRON_RUN_AS_NODE=1` + `CREATE_NO_WINDOW`）静默签发，原子写入共享 `0600` `.wb-device-tokens.state` 供 Python / Go 双内核 5 秒热读；面板新增一键探测/立即刷新与 `docs/DEVICE-TOKEN.md` 方案 0 说明。
- **Opt-in Windows local official `turing-sdk` auto-feeder (default off)**: Adds `backend/wb_device_token_feeder.py` and the `device_token_feeder` settings group to detect the highest-version domestic SDK under `%LOCALAPPDATA%\Programs\WorkBuddy`, silently invoke sibling `WorkBuddy-app.exe` (`ELECTRON_RUN_AS_NODE=1`, `CREATE_NO_WINDOW`), and write tokens into the shared `0600` `.wb-device-tokens.state` store hot-read by both Python and Go, with panel detect/refresh controls and `docs/DEVICE-TOKEN.md` Option 0.
- **修复 Go 网关未列明聊天模型报 `admission denied`（修复 #272）**：仅为 WorkBuddy `cn`/`intl` 聊天账号开启未列明聊天模型兜底（如 `hy4flash-free` 等未出现在缓存 `/v1/models` 中的模型），保持 `/v1/models` 清洁无通配符、严格保留禁用/冷却/白名单与 API Key 权限，并将笼统的 `admission denied` 替换为具体可读拒绝原因；同步托管快照 `wb_gateway_policy.py`。
- **Allow unlisted chat models on Go gateway (fixes #272)**: Enables unlisted chat fallback strictly on WorkBuddy `cn`/`intl` chat accounts (e.g. `hy4flash-free`) while keeping `/v1/models` clean, preserving disabled/cooldown/allowlist and API key guards, replacing generic `"admission denied"` messages with explicit reasons, and forwarding `allow_unlisted_chat=True` in `wb_gateway_policy.py`.
- **两轮 Go 网关 ↔ Python 经典内核口径对齐与缺陷修复**：修复 Go gzip 压缩体 `11-128` 救援与数字码 `11128`、桌面 `harnessVersion: 2.185.0`、双向 `prompt_redact`、异常 `finish_reason` 与计费头剥离、`/v1/messages` 流式 `stop_reason: "tool_use"` / `delta.function_call` / DSML 恢复、Gemini chunked 传输与 4xx 状态保留；修复 Go `model_fallback`（`6004`）运行时切换与 Key 权限校验、反代 `ip_blacklist`、`403/11140` 默认禁用与域级波次熔断、`429/14018` 至次日 04:00 CST、`X-Device-Token` 上限与 VSCode 互斥、`deepSecret` 鉴权头；修复 CodeArts `max_tokens` 65536 兜底/默认并发与 Raccoon/CodeArts 的 `/v1/messages` & `/v1/responses` 多轮兼容及 `protocolResponses` 空指针；补齐 `/v1/balance-summary` 实时扣减与 `realm=all`、`/v1/models` 过滤开关、TTS `stream_format` 校验、常驻模式 CORS `OPTIONS` 预检、生图 `quality` 与生视频 `watermark`、账本时区与 `cost_policy`。
- **Two-round Go ↔ Python parity & bug-fix sweep**: Fixes Go gzip `11-128` rescue & numeric `11128`, desktop `harnessVersion: 2.185.0`, bidirectional `prompt_redact`, abnormal `finish_reason` & billing-header stripping, `/v1/messages` streaming `stop_reason: "tool_use"` / `delta.function_call` / DSML recovery, chunked Gemini + 4xx pass-through, Go `model_fallback` (`6004`) runtime switching & key checks, reverse-proxy `ip_blacklist`, `403/11140` default ban + wave hold, `429/14018` CST reset, `X-Device-Token` caps & VSCode header mutex, `deepSecret` auth headers, CodeArts 65536 `max_tokens` fallback & concurrency, CodeArts/Raccoon `/v1/messages` & `/v1/responses` compatibility + `protocolResponses` nil guard, `/v1/balance-summary` live spend deduction & `realm=all`, `/v1/models` catalog flags, TTS `stream_format` validation, resident CORS `OPTIONS`, image `quality` & video `watermark` forwarding, and ledger TZ/`cost_policy`.

### v2.9.2

- **桌面端会话上报、定时心跳、状态探测与构建元数据版本号兼容**：对齐官方桌面端 `5.13.x` 的 `/v2/plugin/auth/sessions/report` 与 `/heartbeat` 协议（默认关闭，按指纹上报、动态间隔调度、`404/501` 退避、`401/12153` 自动停机直至重登）；设置页新增「桌面端会话上报与心跳」配置卡，账号编辑弹窗新增生命周期状态与一键探测（`POST /accounts/session-probe`）；`wb_updates.is_newer()` 支持剥离本机合法 SemVer 2.0 `+build.meta` 后缀。
- **Desktop session reporting, heartbeat, revocation probe & build-metadata SemVer compatibility**: Clean-room implementation of official desktop `5.13.x` `/v2/plugin/auth/sessions/report` and `/heartbeat` (opt-in, default off; per-account device headers, dynamic `next_heartbeat_seconds`, `404/501` backoff, auto-stop on `401/12153` until re-login), Settings heartbeat card, account lifecycle probe UI (`POST /accounts/session-probe`), and SemVer `+build.meta` stripping for local version comparisons in `wb_updates.is_newer()`.
- **模型清单页移动端精简顶部（PR #268）**：`frontend/dashboard.html` 在手机壳断点（≤860px）隐藏重复的「模型清单」标题（`h2.next-models-heading > span`）、版本后缀 `#modelsRealmTag`、标题下的说明文字（`.tw-inline-actions`）与数据来源横幅 `#modelsSourceLine`，只保留已选计数 `#availModelCount`、搜索框与操作按钮；测试 `tests/_test_model_catalog_mobile.js` 增加 4 项断言。
- **Trim the model catalogue header on phones (PR #268)**: Hides the duplicated 模型清单 heading, `#modelsRealmTag`, description line and `#modelsSourceLine` at ≤860px while keeping count badge, search box and action buttons (`tests/_test_model_catalog_mobile.js` 24 → 28 checks).
- **CLI 身份默认支持 `X-Device-Token` 与三产品供给脚本（整合 PR #270 + `128 KiB / 256 KiB` 上限放宽）**：移除 Python/Go 中 CLI 身份跳过 `X-Device-Token` 的旧限制（CN 默认开启、Intl 仍由 `upstream.device_token_intl` 控制，未配置时不发头且不伪造错误头）；`scripts/device-token/generate.cjs` 新增 `--client workbuddy|cli|vscode`（含 VSCode `@tencent/turing-shield-sdk@1.6.3` `initialize`/`fetchRiskDetect`）并保留变体防呆校验；令牌上限放宽至 **`128 KiB`（131072 字节）**、HTTP 推送请求体放宽至 **`256 KiB`**、Go 状态文件上限放宽至 **`32 MiB`**。新增 `tests/_test_device_token_generator.js` 与 Go `disk_cli_device_token_test.go`。
- **Enable `X-Device-Token` for CLI by default, 3-client feeder script & 128 KiB / 256 KiB caps (integrates PR #270)**: Removed the legacy CLI exemption in Python and Go (CN enabled by default; Intl still gated by `upstream.device_token_intl`; missing tokens omit headers cleanly); expanded `scripts/device-token/generate.cjs` with `--client workbuddy|cli|vscode` while preserving `turing-sdk-variant.json` guardrails; raised token cap to `128 KiB`, push body cap to `256 KiB`, and Go state file cap to `32 MiB`. Adds `tests/_test_device_token_generator.js` and `disk_cli_device_token_test.go`.

- **外部设备令牌面板可视化、单账号诊断接口与国内版 401/12153 说明**：新增脱敏单账号诊断接口 `GET /settings/device-token/accounts/<uid>`（严格按五层优先级与 CLI/国际版边界返回命中来源、前缀、字节数与提示，绝不回显原文）；设置页「设备 Token 文件」卡片新增脱敏状态徽章、一键复制推送 curl 模板、一键「清空推送」（`DELETE /settings/device-token?all=1`）及可折叠的国内版 401/12153 本地说明块；账号详情编辑弹窗新增「外部设备令牌」区域（支持逐号立即检查、复制按号推送 curl 与清除该号推送）。新增 `tests/_test_device_token_panel_ui.js`。
- **External device-token dashboard visualization, per-account status API & CN 401/12153 notice**: Added redacted `GET /settings/device-token/accounts/<uid>` diagnostics mirroring the 5-layer precedence and CLI/Intl gates (never echoing full tokens); enhanced the Settings card with status pills, placeholder push `curl` copy, one-click clear-pushes (`DELETE /settings/device-token?all=1`), and a collapsible local CN 401/12153 notice; added an External Device Token section to the account edit dialog with per-account check, push `curl` copy, and per-account clear. Adds `tests/_test_device_token_panel_ui.js`.

### v2.9.1

- **修复 `device_token_file` 的 1KB 上限把官方 SDK 产出的完整 v3 令牌判空（合并 PR #265，关闭 #264）**：`native/turing-sdk` 生成的真实 `v3:` 设备令牌实测 1054–1250 字节，Python 与 Go 双内核上限统一从 `1024` 放宽到 `4096` 字节（读取留 64B 换行余量），并严格校验**单行可见 ASCII**（`0x21..0x7e`）。
- **Fix 1KB `device_token_file` limit rejecting valid v3 SDK tokens (PR #265, fixes #264)**: Raised both Python and Go caps from `1024` to `4096` bytes (with 64B trailing-whitespace slack) and enforced single-line visible ASCII (`0x21..0x7e`).
- **`X-Device-Token` 五层优先级、按号目录、5s 热读、双内核推送 API 与外部供给脚本**：新增按号/全局推送 API（`PUT/GET/DELETE /settings/device-token*`，落盘于 `0600` 权限 `.wb-device-tokens.state` 且排除出备份，Python/Go 双内核 5s 共读并在请求路径动态刷新、删号自动清理）；`device_token_file` 支持按号目录模式（`<dir>/<uid>.txt` → `<dir>/<uid>`，缺号严格不回退全局，登录发起读 `default.txt`）；附带零依赖外部供给脚本 `scripts/device-token/generate.cjs`（支持 `--out` 与 `--push`，不内置任何官方二进制）；看板状态卡补齐目录/推送/陈旧状态展示；修复 `tests/_test_checkin_state.py` 跨零点硬编码日期。
- **5-layer `X-Device-Token` precedence, per-UID directory mode, 5s cache, dual-engine push API & feeder script**: Added `PUT/GET/DELETE /settings/device-token*` backed by a `0600` `.wb-device-tokens.state` store excluded from backups and hot-read every 5s by both Python and Go (with auto-cleanup on account deletion); `device_token_file` now supports directory mode (`<dir>/<uid>.txt` → `<dir>/<uid>`, strict no-fallback for missing UIDs, `default.txt` on login start); added standalone `scripts/device-token/generate.cjs` (`--out` / `--push`, no bundled official binaries); updated dashboard status display; fixed hardcoded date in `tests/_test_checkin_state.py`.

### v2.9.0

- 请求列表的 CodeArts 行在「账号」列直接显示用户名（`user_name`），鼠标悬停显示账号名称与完整账号 ID（有备注时一并附带），不再回退显示 UID 前 8 位；按需懒加载 CodeArts 账号映射并复用缓存，拉取失败不影响请求列表刷新，非 CodeArts 行保持不变。
- In the request list, CodeArts rows now show the username (`user_name`) in the account column, with a hover tooltip showing the account name and full account ID (plus any note) instead of the first 8 UID characters. The CodeArts account map loads lazily on demand and is cached, failures do not block list refresh, and non-CodeArts rows are unchanged.
- **模型清单移动端布局与文案调整**：`frontend/dashboard.html` 模型清单工具栏窄屏（≤700px）在搜索框右侧新增折叠按钮（`.model-filter-head` + `#modelFilterToggle`，默认收起 `#modelPickActions`，展开后显示全选/全不选/反选/保存勾选/刷新清单/批量测通/重置列宽），桌面端保持原样；按钮文案「刷新模型清单」→「刷新清单」、「批量测试连通性」→「批量测通」，来源横幅与悬停提示同步，英文/繁体词典同步；窄屏模型卡片改为三行：第一行多选框 + 模型 ID（`label` 占满整行），第二行能力标签 + 右侧「详情」按钮（`.model-id-tags` + `.catalog-model-details`），第三行消费倍率与账户类型徽章（`td.rate-cell` 独占整行）。新增 `tests/_test_model_catalog_mobile.js`（24 项断言）。 / **Model catalogue mobile layout and copy tweaks**: `frontend/dashboard.html` adds a collapse toggle next to the search box on narrow screens (≤700px) (`.model-filter-head` + `#modelFilterToggle`, `#modelPickActions` hidden by default and shown when expanded), leaving desktop unchanged; renames "刷新模型清单" to "刷新清单" and "批量测试连通性" to "批量测通" (source banner and tooltips follow, EN/Traditional dictionaries updated); narrow-screen model cards now use three lines: checkbox + model ID on line one (`label` spans the row), capability tags + the "详情" button on line two (`.model-id-tags` + `.catalog-model-details`), and the rate/account-type badges on line three (`td.rate-cell` spans the row). Adds `tests/_test_model_catalog_mobile.js` (24 assertions).
- **新登默认出站身份、重登保留原身份与预热后置**：`AccountPool.add()` 在已有账号重新 OAuth 授权或重新导入时默认保留其已保存的 `product` 出站身份（不再悄悄重置回 `workbuddy`）；新增按版本配置的 `default_login_products`（`cn` / `intl`，默认均为 `workbuddy`）与 `login_warmup_minutes`（默认 `0` 关闭，范围 `0..10080`）设置及登录弹窗单次覆盖项；开启预热后置后，新登录账号仍立即启用入池，但在预热窗口内调度优先级低于已登录一段时间的成熟账号（老号全忙/冷却时自动兜底、到期自动恢复同优先级，支持账号列表一键提前解除），并跳过登录后立即签到。
- **Default login outbound identity, re-login identity preservation, and warm-up deprioritization**: `AccountPool.add()` now preserves an existing account's saved `product` on OAuth re-login or re-import instead of silently resetting it back to `workbuddy`; added opt-in per-realm `default_login_products` (`cn`/`intl`, both defaulting to `workbuddy`) and `login_warmup_minutes` (default `0` disabled, range `0..10080`) settings plus per-login overrides in `#loginModal`; during warm-up newly authorized accounts stay enabled immediately but rank behind mature accounts in Python and Go dispatch (serving as automatic fallback when mature accounts are unavailable and auto-promoting on expiry, with optional early clear from the account list), skipping the immediate post-login check-in.
- **代理槽单槽绑定上限、粘滞会话模板（`{uid}`）、独占槽老号重登、快捷新增与国内出口探测兜底**：代理槽新增可选 `max_accounts` 字段（默认 `0` 不限，设为 `1` 即单槽独占，配合静态/独享出口可实现一号一 IP），手动换槽、重新启用、批量启停、登录选槽、跨池（CodeArts / 小浣熊）绑定与一键「分配代理」均严格遵守剩余名额；支持独占槽内已绑定老号通过 `reloginUid` 复用原席位与粘滞会话完成重新授权；支持在代理槽或账号直填代理用户名中写入 `{uid}` / `{session}` 粘滞会话占位符（Python 与 Go 双引擎同口径派生确定性 12 位会话标识，一条动态住宅代理池模板即可自动分号分 IP）；`probe_proxy_exit()` 在 `api.ipify.org` 不可达或超时时自动回退国内可达 IP 接口；代理槽表底部新增 `+ 新增槽位` 快捷按钮与代理密码掩码切换。
- **Per-slot proxy binding caps, sticky-session templates (`{uid}`), exclusive-slot re-login, quick-add UX, and China exit-probe fallback**: Proxy slots gain an optional `max_accounts` field (default `0` unlimited; `1` enforces single-account exclusivity for 1-IP-per-account static exits) enforced atomically across manual binding, re-enabling, bulk enable, OAuth login selection, cross-pool (CodeArts / Raccoon) bindings, and batch auto-assignment; existing accounts bound to a full exclusive slot can re-authenticate via `reloginUid` reusing their seat and sticky session; proxy userinfo supports `{uid}` / `{session}` sticky-session placeholders expanded identically by Python and Go so one residential pool template yields isolated per-account sticky IPs; `probe_proxy_exit()` falls back to China-reachable IP echo endpoints when `api.ipify.org` is unreachable or times out; the proxy slot table adds a bottom `+ Add slot` button and credential-masking toggle.
- **`X-Device-Token` 全链路、文件优先与 60s TTL（Python + Go）**：统一 `device_token_file` > 账号 `deviceToken` > 全局 `device_token` 优先级并将文件缓存 TTL 缩短为 `60s`；国内版默认开启、国际版默认关闭（新增 opt-in 开关 `upstream.device_token_intl: false`）；Python 登录链路（`POST /v2/plugin/auth/state` 与 `GET /v2/plugin/auth/token`）支持注入并持久化 `deviceToken`（不发往 `LOGIN_ACCOUNT_PATH`，支持 `CODEBUDDY_LOGIN_DEVICE_TOKEN` / `CODEBUDDY_LOGIN_DEVICE_TOKEN_FILE` 环境变量覆盖）；Go 新增 `disk_device_token.go` 并接通请求头与续期路径；新增 [`docs/DEVICE-TOKEN.md`](docs/DEVICE-TOKEN.md) 说明 CN 20 次 `12153` 背景与外部 Feeder 刷新方案。
- **Full `X-Device-Token` chain, file-first precedence & 60s TTL (Python + Go)**: Unified precedence (`device_token_file` > account `deviceToken` > global `device_token`) with a 60s file cache TTL; enabled by default for CN and off by default for Intl (opt-in via `upstream.device_token_intl: false`); Python OAuth login (`auth/state` and `auth/token`, excluding `LOGIN_ACCOUNT_PATH`) injects and persists `deviceToken` with `CODEBUDDY_LOGIN_DEVICE_TOKEN*` env overrides; Go adds `disk_device_token.go` wired into headers and refresh; adds [`docs/DEVICE-TOKEN.md`](docs/DEVICE-TOKEN.md).
- **Python 异常 `finish_reason` 归类与 5.13.x 真机协议头对齐（Python + Go）**：`backend/wb_classic_chat.py` 在流式与非流式收尾识别 `error` / `abort` / `aborted` / `network_error`（非流式保持 HTTP 200 与原响应体，记为 `upstream_aborted`）；`desktop_compat` 非 API Key OAuth 请求补齐 `X-Auth-Method: bearer` 与 base64 JSON `X-Userinfo`；国际版 5.13.4 桌面端对话 UA 对齐双驼峰 `WorkBuddy/5.13.4 WorkBuddy/5.13.4 CLI/2.185.0`（保留 `X-Client-Product: workbuddy-ai`）。
- **Python abnormal `finish_reason` classification & 5.13.x header parity (Python + Go)**: `backend/wb_classic_chat.py` classifies `error`/`abort`/`aborted`/`network_error` in streaming and non-streaming responses (non-streaming keeps HTTP 200/body and records `upstream_aborted`); `desktop_compat` OAuth requests now send `X-Auth-Method: bearer` and base64 JSON `X-Userinfo`; Intl 5.13.4 desktop chat UA aligns to `WorkBuddy/5.13.4 WorkBuddy/5.13.4 CLI/2.185.0` while keeping `X-Client-Product: workbuddy-ai`.

### v2.8.9

- **代码审计全面修复（14 项 P1 + 8 项 P2）**：移除两端将并发限制 `TM.00001041` 误判为积分耗尽的逻辑；Go `providerStream.next()` 放行 `event: error` 并检查嵌套 `error` 对象；双端 `streamToolCallTracker` / `StreamToolCallValidator` 正确合并无 `index` 续片且 Go 端不再吞掉 `[DONE]`、补齐 `review_required` 与 `providerTruncated` 透传；Go 修复 `401` 跨出口回退与重试残留 `providerErr`；双端关闭思考时不注入 `reasoning_summary: "auto"`；Python 修复 `open_chat` `allowed_accounts` 过滤与 `keepalive` 清空 `last_error`、`credit_exhausted_streak` 重置、Anthropic `/v1/messages` `429` 补 `reset_at` / `Retry-After`、音频 `<3` 号池保留真实上游错误、`_fetch_credits_fallback` 保留旧签到快照时间戳并刷新续期后 `headers`、`sweep_growth_tasks` 跳过 `auto` 任务接取并先领取已达标项；前端对齐 `stats_tz_beijing`、排除已确认吊销账号、修复 `openActivityHistoryFailed(realm)`、跨按钮互斥与重签失败计数刷新、`#logGroups` 按分类筛选与北京时间/单调标记已读、`renderGrowthAccounts` 跳过国际版下拉、`sweepGrowthTasks` 计入无 `failed` 的失败及 PR `#251` 手机端 CSS 优先级。
- **Post-v2.8.8 audit fixes (14 P1 + 8 P2)**: Stopped treating transient concurrency limit `TM.00001041` as credit exhaustion in Go and Python; let Go `providerStream.next()` classify SSE `event: error` and nested `error` objects; merged index-less tool call continuations on both engines and preserved `[DONE]` + `review_required` + `providerTruncated` in Go; fixed Go `401` cross-realm failover and stale `providerErr` reuse; stopped injecting `reasoning_summary: "auto"` when reasoning is disabled; scoped Python `open_chat` fast-429 to `allowed_accounts`, kept `last_error` during active cooldown, reset `credit_exhausted_streak` on enable/clear/relogin/non-credit error, added `reset_at`+`Retry-After` on Anthropic CodeArts 429, preserved last upstream error on `<3`-account audio pools, preserved stale `prev_checkin` timestamp and refreshed post-recovery headers in credit fallback, and fixed `auto` task handling in `sweep_growth_tasks`; fixed frontend `stats_tz_beijing` check-in/log TZ parity, confirmed-revocation exclusions, realm-filtered failed checkin modal, retry count/concurrency locks, `#logGroups` category filtering and monotonic acks, intl picker isolation, `sweepGrowthTasks` `ok:false` accounting, and PR #251 mobile CSS specificity.
- **修复 CodeArts 积分耗尽、凭证失效与 Go 换号重试上限（#243、#244、#245、#246）及每日积分换算小样本尖峰（#236）**：Go 补读 `error_msg` 并将 `TM.00001050` / 积分耗尽 `400` 与内嵌 SSE 错误映射为 `429` + 10 分钟账号冷却；Go `401/429`/首包前失败换号上限按 `clamp(账号数 - 1, 2, 8)` 动态计算；Python 识别 `refresh code has expired` / `invalid refresh token` 标 `needs_relogin`，`CREDIT_EXHAUSTED` 按 600s→3600s 指数退避、单请求最多探测 4 个耗尽号、全池冷却直返 `429` + `reset_at` 并补 `Retry-After`；前端 `#modelCreditTrend` 默认勾选「隐藏小样本尖峰」（表格保留并标记 `小样本`）。
- **Fixes for CodeArts credit exhaustion, refresh expiry, Go retry cap (#243–#246) and credit-trend low-sample spikes (#236)**: Go reads `error_msg`, maps `TM.00001050`/credit-exhausted `400` and embedded SSE errors to `429` with a 10m account cooldown, and scales `401/429`/pre-emit retries to `clamp(accounts - 1, 2, 8)`; Python recognizes `refresh code has expired` / `invalid refresh token` for `needs_relogin`, applies exponential backoff (600s→3600s) with a 4-account per-request probe cap on `CREDIT_EXHAUSTED`, returns `429` with `reset_at` when all accounts are credit-cooled, and emits `Retry-After` on 429; `#modelCreditTrend` hides low-sample spike days from the chart by default while keeping them badged in the table.
- 语音（TTS/ASR）所有账号都失败时，不再统一回一句无信息量的 `502 {"code":"audio_upstream_failed","message":"audio request failed on every account"}`。上游真实的拒绝原因（401、402/429、5xx、AudioError、传输层异常）此前在换号重试里被逐个丢弃，排查时几种完全不同的故障长得一模一样。现在 `wb_audio.exhausted_error(last)` 保留最后一次失败的 code / message / detail（状态码仍是 502，没有失败记录时回退原文案），传输层异常单列 `audio_transport_error`。
- When every audio (TTS/ASR) account fails, the gateway no longer answers with the blank `502 {"code":"audio_upstream_failed","message":"audio request failed on every account"}`. The real upstream reasons (401, 402/429, 5xx, `AudioError`, transport errors) were dropped on each retry, making very different failures look identical in logs. `wb_audio.exhausted_error(last)` now keeps the last failure's code / message / detail (status stays 502, falling back to the old text when there is no recorded failure), and transport errors get their own `audio_transport_error` code.

- 统计时区开关（`stats_tz_beijing`）对签到 / 活跃的当日闸门与积分包时间戳不生效：`can_checkin()` / `can_daily_chat()` / `can_report_activity()` 与 `_mark_checkin_done()` 用宿主机 `time.strftime` 判定「今天」，积分包的 `create_time` / 到期解析 / 查询起点与 `credits.updated_iso` 也是宿主机时区，导致跨零点闸门和活动历史的动作关联在 UTC 宿主机上整体差 8 小时。现在这些写入与比较统一走 `wb_time`，开关关闭时行为与原实现一致。
- The statistics timezone switch (`stats_tz_beijing`) did not reach the check-in / activity day gates or credit-package stamps: `can_checkin()` / `can_daily_chat()` / `can_report_activity()` and `_mark_checkin_done()` compared "today" with host `time.strftime`, and package `create_time` / expiry parsing / query start plus `credits.updated_iso` used the host timezone too, shifting cross-midnight gates and activity-history action linkage by 8 hours on UTC hosts. These writes and comparisons now go through `wb_time`, which passes through unchanged when the switch is off.

- 签到成功后立即刷新积分快照：此前 `Account.checkin()` 只写 `last_checkin`，面板的剩余积分与积分包列表要等下一轮后台刷新才更新，用户刚签完看到「+100 积分」但总数没变。现在签到成功会顺手调用一次 `fetch_credits()`，刷新失败不影响签到结果。
- Refreshing credits right after a successful check-in: `Account.checkin()` used to only write `last_checkin`, so the panel's remaining credits and package list stayed stale until the next background refresh. A successful check-in now calls `fetch_credits()` once; a refresh failure does not affect the check-in result.

- 手机端 ≤400px 视口（iPhone SE/mini 一档）下，账号工具栏里「扫描桌面客户端 / 签到记录 / 导入 / 导出」一排需要 289px，而 360px 视口里工具栏只有 284px，导出按钮被挤到第二行单独占一排；「刷新积分 / 刷新凭证 / 测试 / 批量操作」同理。现在 ≤400px 把分组内按钮内边距收到 `0 9px`、分组间距 3px、分组内边距 2px，两排各 4 个按钮都能放下，高度仍是 36px，触控尺寸与字号不变。
- On phones ≤400px wide (iPhone SE/mini class), the account toolbar row 「扫描桌面客户端 / 签到记录 / 导入 / 导出」 needs 289px while the toolbar is only 284px at 360px viewport, so the export button wraps onto its own line; the same happens to 「刷新积分 / 刷新凭证 / 测试 / 批量操作」. At ≤400px, grouped button padding is now reduced to `0 9px` with 3px group gap and 2px group padding, fitting four buttons per row at the same 36px height, touch size and font size.

- **积分明细弹窗每次打开滚回顶部**：`openCreditsDetail()` 打开时把 `.modal-bd` 的 `scrollTop` 归零。积分包按到期时间排序、签到与免费包排在最前，上一次看明细滚到中间后重新打开会停在旧位置，看起来像签到积分没到账。 / **Reset the credit-detail modal scroll on open**: `openCreditsDetail()` now sets `.modal-bd`'s `scrollTop` back to 0, so reopening after scrolling no longer lands mid-table with the check-in and free-plan packages scrolled out of view.

- **国际版积分快照补写签到状态**：`_fetch_credits_cn_detailed()` 的 `checkin-activity-status` 查询抽成 `_fetch_checkin_status()`，国际版积分刷新（`_fetch_credits_fallback()`）也抓这份状态写入 `credits.checkin`，面板积分明细里的「每日签到 / 连续天数 / 签到奖励」在国际版账号上不再空着；查询失败或空载荷保留上一份快照，不写空值。 / **Record check-in status in the intl credit snapshot**: the `checkin-activity-status` query in `_fetch_credits_cn_detailed()` moves into `_fetch_checkin_status()`, and the intl credit refresh (`_fetch_credits_fallback()`) now fetches the same status into `credits.checkin`, so the panel's daily check-in / streak / reward rows are populated for intl accounts; a failed query or empty payload keeps the previous snapshot instead of writing blanks.

- **修复 5xx 响应体非字节时的 `http_error_detail` 崩溃**：`urllib.error.HTTPError` 无 `fp` 时 `read()` 返回空串 `""` 而不是 `bytes`，`http_error_detail()` 无条件 `.decode()` 抛 `AttributeError`，把 502/503/504 的出口退避、500 的延迟刷新与模型级 5xx 判定整条打断（`_test_breaker_fairness.py` / `_test_egress_backoff.py` / `_test_pool_backoff.py` 因此各挂 1~2 例）。现在非 `bytes` 响应体按文本编码成 UTF-8 字节，`read_http_error()` 也做同样归一，并补两例回归。 / **Fix `http_error_detail` crash on non-bytes 5xx bodies**: when `urllib.error.HTTPError` has no `fp`, `read()` returns the empty string `""` rather than `bytes`, and the unconditional `.decode()` raised `AttributeError`, breaking the 502/503/504 egress backoff, the 500 delayed-refresh and the model-scoped 5xx checks (`_test_breaker_fairness.py` / `_test_egress_backoff.py` / `_test_pool_backoff.py` each failed 1-2 cases). Non-bytes bodies are now encoded to UTF-8 bytes and `read_http_error()` normalises the same way, with two regression cases added.

- 补齐 5.13.x 真机出站 chat body 字段（`cache_retention` / `reasoning_summary` / `extra_vars`）与 `X-Auth-Method` / `X-Feature-Module`；Python + Go 新增流尾半截 `tool_call` JSON 校验；运行日志「错误与警告汇总」升级为按时间窗口与错误类型优先级聚合并支持已读/隐藏已读；「一次性 / 活动福利」新增纯接取/领奖的「补领清扫」（`POST /tasks/sweep`）与串行逐号进度。
- Aligned 5.13.x outbound chat body extras (`cache_retention` / `reasoning_summary` / `extra_vars`) and `X-Auth-Method` / `X-Feature-Module`; added end-of-stream truncated `tool_call` JSON validation in Python + Go; upgraded the log error summary panel with time windows, error-code classification, and ack/hide-read state; added pure accept+claim task sweep (`POST /tasks/sweep`) with per-account progress.

- 「每日任务」重构为总控 / 国际版 / 国内版三卡布局，新增对称的「全部国际账号 (批量)」选择器、今日签到进度条与失败快捷跳转，明确「全局错峰」作用域；账号列表「快捷签到」更名为「快捷补签」并在「签到记录」弹窗内新增单条与批量失败重签；WorkBuddy 自动化任务 6 个按钮与工具栏快捷补签补齐串行逐号进度（一次性任务实时追加日志）。CodeArts / 小浣熊批量按钮进度列为后续待办。
- Refactored Daily Tasks into three cards (master / Global / China) with a symmetric Global account picker, today's progress bar, clickable failed-count pill, and an explicit "Global stagger" label; renamed the accounts toolbar button from "快捷签到" to "快捷补签" and added single/batch failed retry inside the Check-in Log modal; added serial per-account progress to all 6 WorkBuddy automation buttons and toolbar quick retry (with live log streaming for one-time tasks). CodeArts / Raccoon batch progress remains queued for a follow-up.

## 六、致谢与免责声明

本项目在协议逆向、风控规避与工程化过程中参考并致谢以下开源项目（排名不分先后）：

- **协议与风控参考**：[Sliverkiss/workbuddy2api](https://github.com/Sliverkiss/workbuddy2api) · [L0NE-6/WorkBuddy-Daily](https://github.com/L0NE-6/WorkBuddy-Daily) · [88lin/workbuddy-auto-signin](https://github.com/88lin/workbuddy-auto-signin) · [linguo2625469/workbuddy2api-panel](https://github.com/linguo2625469/workbuddy2api-panel) · [misakano7545/workbuddy2api-panel](https://github.com/misakano7545/workbuddy2api-panel) · [Zhengyuuuui/workbuddy2api](https://github.com/Zhengyuuuui/workbuddy2api) · [yuanyuanyuan430/workbuddy2api-hub](https://github.com/yuanyuanyuan430/workbuddy2api-hub) · [CangShui/workbuddy-cliproxy-fix](https://github.com/CangShui/workbuddy-cliproxy-fix) · [lovingfish/workbuddy-cliproxy](https://github.com/lovingfish/workbuddy-cliproxy) · [mmqz/cpa-multi-plugins](https://github.com/mmqz/cpa-multi-plugins) · [rsfree/xhx2api](https://github.com/rsfree/xhx2api) · [aimod-cc/Agent2API](https://github.com/aimod-cc/Agent2API) · [ardeyouxipianyi/workbuddy2api](https://github.com/ardeyouxipianyi/workbuddy2api) · [deepseek-ai/deepseek-harness](https://github.com/deepseek-ai/deepseek-harness)
- **打包与生态**：[aodianjun/workbuddy2api-hub](https://github.com/aodianjun/workbuddy2api-hub)（OpenWrt）· [YTjungle666/workbuddy2api-hub](https://github.com/YTjungle666/workbuddy2api-hub)（Rust 分支）· [astral-sh/python-build-standalone](https://github.com/astral-sh/python-build-standalone)（便携运行时）

**免责声明**：本项目仅用于协议研究与个人开发测试，不提供商业服务或可用性担保。因使用非官方客户端导致的一切风险由使用者自行承担。

<p align="center">
  <a href="https://star-history.com/#niyouqianma/workbuddy2api-hub&Date">
    <img src="https://api.star-history.com/svg?repos=niyouqianma/workbuddy2api-hub&type=Date" alt="Star History Chart" width="760">
  </a>
</p>
