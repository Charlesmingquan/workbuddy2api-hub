# NAS / 群晖 Docker 部署与升级指南

针对群晖 Synology（DSM 7.2+ Container Manager）、威联通 QNAP、飞牛 fnOS、绿联等 NAS 设备，推荐使用官方发布的多架构 Docker 镜像，而不单独维护 `.spk` 原生套件：

- **镜像地址**：`ghcr.io/niyouqianma/workbuddy2api-hub:latest`（也提供固定版本标签，如 `:v2.5.3`）
- **支持架构**：`linux/amd64`（Intel / AMD x86 NAS）与 `linux/arm64`（Arm64 NAS，镜像内已预编译 Go/uTLS 客户端指纹桥，开箱即用，无需宿主机安装 Go/Node）
- **数据完全持久化**：所有账号凭证、配置与用量统计都存放在挂载卷 `/app/accounts` 与 `/app/usage` 中，后续拉取新版镜像重建容器**不会丢失任何数据**。

---

## 一、群晖 Container Manager 部署步骤

1. 在 File Station 中新建两个持久化目录（示例路径）：
   - `/volume1/docker/workbuddy2api/accounts`
   - `/volume1/docker/workbuddy2api/usage`
2. 打开 **Container Manager → 项目 → 新增**：
   - 项目名称填 `workbuddy2api`
   - 路径选择 `/volume1/docker/workbuddy2api`
   - 来源选 **创建 docker-compose.yml**，填入下方配置并启动：

```yaml
services:
  wb-proxy:
    image: ghcr.io/niyouqianma/workbuddy2api-hub:latest
    container_name: wb-proxy
    restart: unless-stopped
    ports:
      - "8788:8788"
    environment:
      - HOST=0.0.0.0
      - PORT=8788
      - TZ=Asia/Shanghai
      # 留空则首次启动自动生成高强度 API Key 并打印到容器日志（写入 ./accounts/settings.json）
      # - API_KEY=sk-your-custom-key
      # 若通过群晖内置反向代理或 Nginx 对外暴露，建议配置可信反代网段，使登录限流与入站 IP 黑名单识别真实客户端 IP：
      # - WB_TRUSTED_PROXIES=127.0.0.1,172.16.0.0/12,192.168.0.0/16
    volumes:
      - ./accounts:/app/accounts
      - ./usage:/app/usage
```

> 若群晖提示宿主机目录权限问题，可在环境变量或 `user:` 中指定非 root 用户的 `PUID`/`PGID`（需先确保对应账号对 `accounts` 与 `usage` 拥有读写权限），默认 `0:0` 可直接运行。

---

## 二、访问与安全提醒

- 容器启动后访问 `http://<NAS内网IP>:8788/` 打开控制台，默认面板登录密码为 **`admin`**，请登录后第一时间在 **设置 → 常规与安全** 修改密码。
- 查看自动生成的 API Key：在 Container Manager 打开 `wb-proxy` 容器的 **日志**，或登录 Web 控制台 **接入与限额** 页查看/新增独立 API Key。

---

## 三、升级到最新版本（零数据丢失）

- **命令行（SSH）**：
  ```bash
  cd /volume1/docker/workbuddy2api
  docker compose pull && docker compose up -d
  ```
- **Container Manager 图形界面**：
  - 在 **映像** 中对 `ghcr.io/niyouqianma/workbuddy2api-hub:latest` 点击 **更新 / 重新拉取**；
  - 回到 **项目 → `workbuddy2api` → 操作 → 重建 / 清理并重启**。

> 国内 NAS 网络拉取 GHCR 较慢时，可在 DSM Docker 注册表或镜像加速配置中添加可用镜像代理（或通过梯子代理拉取镜像）。

---

## 四、为什么不提供群晖 `.spk` 套件？

- 群晖 DSM 6 / 7.0 / 7.1 / 7.2+ 与 x86_64 / armv8 / armv7 套件签名、Python 运行时和文件系统权限差异较大；
- 本项目每发布一个 Release 标签，GitHub Actions 都会自动构建并推送 `linux/amd64` + `linux/arm64` 多架构 Docker 镜像，直接用 Container Manager 的 **项目（Compose）** 管理比 `.spk` 更稳定，也更容易跨 NAS / 服务器迁移备份。
