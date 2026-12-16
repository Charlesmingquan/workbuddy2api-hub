# WorkBuddy2API-Hub — Multi-Account Gateway for International & China Editions

[简体中文](README.md) | **English**

> [!IMPORTANT]
> **Official Telegram Group**: [https://t.me/wb2apihub](https://t.me/wb2apihub)
>
> **Credential Security**: This is a self-hosted local gateway. It reads the account credentials you import from your local account directory (`data/accounts/` in a fresh checkout or `accounts/` in a standard release) to call upstream APIs. It never uploads credentials to third-party servers and contains no hidden telemetry or collection logic. If you ever exposed this service to the public internet, shut down public access immediately, revoke all OAuth and device authorizations on the official platform, and wait until old tokens return `401` before re-authorizing.

> [!WARNING]
> **Upstream enforcement against unofficial clients is tightening.**
>
> - **Bans**: Detection and blocking of unofficial clients stepped up noticeably on the afternoon of 2026-10-23.
> - **Maintenance**: The maintainer currently has a heavy workload and cannot guarantee timely updates or replies.
> - **Availability**: Upstream may tighten checks further at any time and break this project.
> - **Account Risk**: You take full responsibility for any rate limits, restrictions, or bans resulting from using an unofficial client.

This project is for protocol research and personal use only. Use the official client whenever possible, do not log in with your primary account, do not share accounts, and do not use this for commercial resale.

<p align="center">
  <a href="https://github.com/niyouqianma/workbuddy2api-hub/releases"><img src="https://img.shields.io/badge/Release-v2.7.3-2496ED?style=flat-square" alt="Version 2.7.3"></a>
  <img src="https://img.shields.io/badge/Python-3.9+-blue.svg?style=flat-square" alt="Python">
  <img src="https://img.shields.io/badge/API-OpenAI_Compatible-412991?style=flat-square" alt="OpenAI API">
  <img src="https://img.shields.io/badge/Dual_Realm-Intl_&_CN-0DBD8B?style=flat-square" alt="Dual Realm">
  <img src="https://img.shields.io/badge/License-MIT-green.svg?style=flat-square" alt="License">
  <img src="https://img.shields.io/badge/Maintenance-Resumed-0DBD8B?style=flat-square" alt="Maintenance resumed">
</p>

> **Having trouble with Go?** [Switch to Python or roll back to v2.6.1 or v2.4.1](#if-the-go-gateway-does-not-work).

## Key Features

- **Standard API Compatibility**: Exposes WorkBuddy (International and China editions), Huawei Cloud CodeArts, and SenseTime Raccoon as OpenAI-compatible endpoints (Chat Completions and Responses), so they work directly with Codex, Claude Code, NextChat, and other clients.
- **Ready to Run Anywhere**: Includes a portable Windows build with a bundled minimal Python runtime, one-line Docker deployment, NAS setups (Synology / fnOS), and OpenWrt router packages (`.ipk` / `.apk`).
- **Multi-Account Pool & Egress Isolation**: Import accounts via browser OAuth, bind each account to its own HTTP/SOCKS5 proxy slot, isolate device fingerprints, and rotate quotas with automatic failover.
- **Automated Perks & Check-ins**: Runs CN growth tasks, Starbucks / Journalists' Day promo events, mini-program tasks, gas station check-ins, and Cat Travel, plus International daily active sessions, International daily check-in (on by default, configurable on the Tasks page, preserves opt-outs on upgrade) and CodeArts / Raccoon auto check-ins. Tasks that require real human interaction (mobile app chats, WeChat official account follows, charity donations) only show a reminder and are never faked.
- **Web Dashboard**: Built-in UI for live request logs, token and credit tracking, per-key permission controls (model and account allowlists), and quota guardrails.
- **One-Click Workspace Launch**: `start-workbuddy-all.bat` runs `--probe-only` first to check if a healthy instance is already listening before starting the gateway and launching the WorkBuddy app, preventing duplicate instances or accidental connections to an unknown process.

> **Built with Vibe Coding**: This repository is 100% AI-assisted: human developers define the architecture and product goals, while AI assistants handle protocol reverse engineering, request routing, WAF fingerprint sanitization, and UI code.

> **Before Opening a PR**: Read and follow [`CONTRIBUTING.md`](CONTRIBUTING.md) closely. Commit format, test gates, and end-to-end smoke test rules are all documented there (AI and agent contributors must follow the hard rules section).

---

## If the Go gateway does not work

Try **Settings → Gateway Engine → Python** first. Restart as prompted and check the active engine. This keeps the current SQLite ledger. If the panel is unavailable, set `WB_GATEWAY_ENGINE=python` for the unified launcher and restart. In Docker Compose, add the variable to the service environment and recreate the container. Remove the variable and recreate the container to allow panel selection again.

If you need the older Python application, try [**v2.6.1**](https://github.com/niyouqianma/workbuddy2api-hub/releases/tag/v2.6.1) first. It supports SQLite. Choose [**v2.4.1**](https://github.com/niyouqianma/workbuddy2api-hub/releases/tag/v2.4.1) if you have a matching JSONL backup. It cannot read the newer SQLite ledger directly.

1. Pause automatic updates, drain requests and stop the gateway. Save the complete current data directory, all mounted volumes, Compose configuration and `.env`. Restoring a snapshot will omit later changes. If you lack a compatible backup, prefer switching engines.
2. On Windows, extract the older release into a separate directory, restore a working copy of its matching data and run `start-wb-proxy.bat`.
3. In Docker, pin `ghcr.io/niyouqianma/workbuddy2api-hub:v2.6.1` or `ghcr.io/niyouqianma/workbuddy2api-hub:v2.4.1`. Point the mounts at copies of the old data, keep your ports, and use the image's default entrypoint. Run `docker compose pull wb-proxy`, then `docker compose up -d --no-build wb-proxy`. Never share writable storage between instances.
4. Check the version, accounts, key permissions, usage history and streaming responses before resuming traffic. Keep both backups. See the [rollback guide](https://github.com/niyouqianma/workbuddy2api-hub/blob/v2.7.3/docs/hybrid/Upgrade-2.7.0.md).

---

## 1. Quick Start

### 1.1 Run Locally

- **Windows**: Double-click `start-wb-proxy.bat` (runs silently in the background with a separate log window), or `start-wb-proxy-visible.bat` for a foreground console window.
- **macOS / Linux**: Double-click `start-wb-proxy.command` or run `./start-wb-proxy.sh [port]` in a terminal (defaults to port `8788`, requires Python 3.9+).
- **LAN Sharing Mode**: Run `start-wb-proxy-lan.bat` (Windows) or `./start-wb-proxy-lan.sh` (macOS/Linux). On first start, it generates a strong API key and prints it to the console.
- Once running, open:
  - **Web Dashboard**: `http://127.0.0.1:8788/` (default password is `admin`; change it in Settings right after your first login)
  - **API Base URL**: `http://127.0.0.1:8788/v1`

### 1.2 Docker Deployment

Prebuilt multi-arch images are published on GHCR, so no local build is needed.

**Option 1: One-Line Script (Recommended)**

```bash
# Official GitHub source:
curl -fsSL https://raw.githubusercontent.com/niyouqianma/workbuddy2api-hub/main/quick-deploy.sh | bash

# Mainland China / NAS mirror:
curl -fsSL https://gh-proxy.com/https://raw.githubusercontent.com/niyouqianma/workbuddy2api-hub/main/quick-deploy.sh | sudo bash
```

> For public-facing setups or reverse proxies, pass `WB_DEPLOY_MODE=public` before `bash` and terminate TLS with Nginx, Caddy, or Cloudflare Tunnel.

**Option 2: Standalone Docker Compose**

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
    volumes:
      - ./accounts:/app/accounts    # Account credentials & settings (persistent)
      - ./usage:/app/usage          # Usage logs (persistent)
```

Update with `docker compose pull && docker compose up -d`. For Synology, fnOS, UGREEN, and other NAS permission details, see **[docs/NAS-DOCKER.md](docs/NAS-DOCKER.md)**.

The Docker image already ships with a compiled Go/uTLS bridge for its architecture, so Go does not need to be installed inside the container. `WB_TLS_FINGERPRINT` defaults to `auto` when unset; if you want to disable the bridge completely, set `WB_TLS_FINGERPRINT=python`. Your mounted accounts, settings, and usage logs remain untouched.

### 1.3 Run from a source checkout

Run this command from the repository root with Python 3.9 or later.

```sh
python -X utf8 backend/wb_proxy.py --port 8788
```

This direct entry point skips the upgrade wizard. It checks `--gateway-engine`, then `WB_GATEWAY_ENGINE`, then `gateway_engine` in `settings.json`, defaulting to Python. Use the launcher for guided migration.

- Root launch scripts stay in place. Python modules live in `backend/`, including `backend/wb_webgateway/`. The dashboard is at `frontend/dashboard.html`, web assets are in `frontend/web/`, and the Go module is in `gateway/`.
- Fresh source installs use `data/accounts/` and `data/usage/`. Existing root-level `accounts/` and `usage/` are detected automatically. Leave existing data in place. If both the root and `data/` contain live data, startup stops. Back up both sets, verify their contents and keep one active set.
- Standard release archives, Docker images and OpenWrt packages keep their flat layout. Keep existing volume mounts. The separate Windows x64 ZIP includes WorkBuddy2API.exe, data/ and internal/. Back up your installation before copying your data into the new folder.

### 1.4 Outbound TLS Bridge (Default: `auto`)

Starting with this release, installations without an explicit TLS mode default to `WB_TLS_FINGERPRINT=auto`. The gateway tries the bundled Go/uTLS bridge first, and automatically falls back to Python/OpenSSL within the same process if the binary is missing, the architecture is unsupported, the bridge fails to start or exits mid-run, or a request uses a custom CA or incompatible proxy. It will not repeatedly respawn a broken bridge, and your proxy routes and certificate verification stay intact. Supported portable, Docker, and OpenWrt packages bundle the bridge binary, so you do not need Go installed.

To force a specific backend:

```sh
WB_TLS_FINGERPRINT=python   # Force Python/OpenSSL
WB_TLS_FINGERPRINT=node     # Force the bridge; fail explicitly if unavailable
```

Do not set `WB_TLS_BRIDGE=off` when using `node` mode, or it will be treated as an explicit bridge opt-out and fall back to Python. On OpenWrt, configure it with `uci set workbuddy2api.main.tls_mode='auto'` (or `'node'` / `'python'`). You can inspect the active mode, recent routes, and fallback reasons via `/health`, `/settings`, or the dashboard network settings. Before downgrading to an older version that does not recognize `auto`, set `WB_TLS_FINGERPRINT=python` temporarily. See [`docs/OUTBOUND-HEADER-AUDIT.md`](docs/OUTBOUND-HEADER-AUDIT.md) for per-route header order and proxy/bridge header isolation details.

### 1.5 Native CodeArts Third Realm

The gateway includes an in-process Huawei Cloud CodeArts client with chat SSE translation and automatic check-in, with no external bridge process required:

1. Open the dashboard -> **Settings -> CodeArts Access**, check **Enable CodeArts Realm**, and save.
2. Switch to the **CodeArts** tab at the top of the dashboard and click **+ Add Account (OAuth)** to complete Huawei Cloud authorization.
3. Under **Settings -> API Keys**, create a key bound to the `CodeArts` realm (or global) and start sending requests.

CodeArts model IDs match the upstream catalog **literally**: `deepseek-v4.1-flash` and `deepseek-v4.1-flash-1017` are two distinct models with no aliasing or silent fallback. Query `/v1/models?realm=codearts` to get the exact available IDs for your account and pass them verbatim.

### 1.6 Native SenseTime Raccoon Fourth Realm

The gateway includes an in-process SenseTime Raccoon (`office-raccoon` / `xiaohuanxiong.com`) integration supporting chat, image generation/editing, single-flight token refresh, and automatic check-in:

1. Open the dashboard -> **Settings -> Raccoon Access**, check **Enable Raccoon Realm**, and save (disabled by default with zero impact on existing realms).
2. Switch to the **Raccoon** view at the top of the dashboard and click **+ Add / Import Account** to onboard via any of three methods:
   - **Browser OAuth Loopback**: Automatic local `/auth/callback` redirect or manual remote callback relay;
   - **Local Desktop `auth.json` Scan & Import**: Read-only scan with masked preview for local Office Raccoon desktop credentials;
   - **Credential Paste Import**: Accepts raw `auth.json`, callback URLs, `ac_...` authorization codes, bare JWTs, or `refresh_token`.
3. Chat & Images:
   - Chat: Routes `/v1/chat/completions`, `/v1/responses`, and `/v1/messages`, automatically translating `title` to `X-RACCOON-Title`, stripping incompatible `temperature`, enforcing `min_output_tokens`, and clamping out-of-range `max_tokens`;
   - Images: Supports `/v1/images/generations` and `/v1/images/edits` (`multipart/form-data`, model `raccoon-image-gen` and compatible aliases) with automatic size clamping (`3840` edge / `3840x2160` max pixels);
   - Bind API keys to `raccoon` under **Settings -> API Keys** and query `/v1/models?realm=raccoon` for available models.

### Backup & Restore

Under **Settings -> System & Maintenance -> Backup & Restore**, you can export a full ZIP archive containing accounts, settings, complete usage logs (including archived segments), and subscription bridge data. Keep the exported file private since it contains credentials and API keys.

When importing a ZIP, the gateway validates it first before letting you click **Schedule Restore**. The data directories are swapped on the next gateway restart, while the previous state is preserved under `.wb-data-backup/<backup_id>/previous/` in each directory. If the backup includes a dashboard password, use that password after the restart.

---

## 2. Accounts & API Key Permissions

### 2.1 Account Import & Proxy Slots

- Open `http://127.0.0.1:8788/`, click **+ Add Account (OAuth)**, and sign in through the official browser flow to save the account locally.
- **Dedicated Proxy Slots**: Configure named HTTP or SOCKS5 outbound proxies (with optional username/password auth) in the dashboard and bind each account to its own slot. Both identity checks and model requests for that account will route through its assigned proxy.

### 2.2 Multi-API Key Management

In **Settings**, you can issue multiple API keys with fine-grained rules:
- **Realm Binding**: Lock a key to International, China, CodeArts, or Raccoon.
- **Model Allowlist**: Supports wildcard patterns (such as `deepseek*`, `gpt-6-astra`); disallowed models are rejected locally with `400`.
- **Account Allowlist**: Restrict a key to specific accounts in the pool.
- **Usage Breakdown**: The dashboard tracks request counts, token usage, cache hits, and credits per key.

---

## 3. Client Setup

- **Base URL**: `http://127.0.0.1:8788/v1` (or `http://<LAN_IP>:8788/v1` over LAN)
- **API Key**: Any key created in Dashboard -> Settings
- **Model Name**: Any official model ID returned by `/v1/models` (such as `deepseek-v4.1-flash`, `gpt-6-astra`, `hy3`)

**Codex CLI / Responses API**

```bash
export OPENAI_BASE_URL="http://127.0.0.1:8788/v1"
export OPENAI_API_KEY="your_dashboard_api_key"
```

**Claude Code / Anthropic Messages (Experimental)**

Experimental Messages API translation is disabled by default due to differences in long-session prompt cache hit rates:

```bash
# Start the gateway with WB_ENABLE_ANTHROPIC_MESSAGES=1, then configure:
export ANTHROPIC_BASE_URL="http://127.0.0.1:8788"
export ANTHROPIC_API_KEY="your_dashboard_api_key"
```

**Claude Desktop Direct (`claude-*` Model Names)**

Claude Desktop's third-party inference setting only accepts `claude-*` model IDs. The gateway maps them by prefix to real upstream models and reports the actual model ID back:

| Client Model ID | Actual Upstream Model |
|---|---|
| `claude-sonnet-5` | `deepseek-v4.1-flash` |
| `claude-opus-4-1` | `deepseek-v4-pro` |
| `claude-haiku-4-5-20251001` | `deepseek-v4.1-flash` |

The same inbound hook normalizes custom client reasoning levels (`xhigh` / `ultra`) to upstream `max` (unless the target model explicitly declares support for them), logged as `effort_from=... effort_to=...`. See **[docs/CLAUDE-DIRECT-AND-EFFORT.md](docs/CLAUDE-DIRECT-AND-EFFORT.md)** for the full mapping table, flags, `thinking.budget_tokens` conversion, and verification commands.

---

## 4. Environment Variables

| Variable | Default | Description |
|---|---|---|
| `PORT` | `8788` | Listening port for the gateway |
| `API_KEY` | Auto-generated | Initial API key (superseded once multiple keys are configured in the dashboard) |
| `WB_DEPLOY_MODE` | `lan` | Deployment mode: `lan` (`0.0.0.0`), `local` (`127.0.0.1`), or `public` |
| `WB_MAX_PAYLOAD_BYTES` | `16777216` | Max request body size in bytes (default 16 MB; supports 1–256 MB) |
| `WB_USAGE_ROTATE_BYTES` | `8388608` | Usage log rotation threshold in bytes (default 8 MiB; `0` disables rotation). See [usage directory guide](data/usage/README.txt) |
| `WB_CHAT_SLOT_WAIT` | `30` | Seconds to wait for a concurrency slot (shared between global chat slots and per-key `concurrency_limit`); times out with `429` |
| `WB_ENABLE_ANTHROPIC_MESSAGES` | `0` | Enable experimental Anthropic Messages protocol translation |
| `WB_CLAUDE_ALIASES_ENABLED` / `WB_EFFORT_ALIASES_ENABLED` | `0` | Set to `1` to enable `claude-*` prefix mapping / reasoning effort normalization |
| `WB_CLAUDE_ALIASES` | Built-in table | Replace the `claude-*` mapping table (`prefix=target` or JSON object; `off` to disable). Defaults: `claude-opus*=deepseek-v4-pro`, `claude-sonnet*` / `claude-haiku*=deepseek-v4.1-flash` |
| `CLAUDE_ALIAS_OPUS` / `CLAUDE_ALIAS_SONNET` / `CLAUDE_ALIAS_HAIKU` | Built-in table | Override the target for a single Claude model family |
| `WB_EFFORT_ALIASES` | `xhigh:max,ultra:max` | Reasoning effort alias table; rewrites unsupported effort levels to the target (`off` passes through unchanged) |
| `WB_BACKGROUND_MODEL_TARGET` | Empty | Target model for background alias rewrites (such as DSH client auto-mapping) |
| `WB_CA_BUNDLE` | Empty | Path to a custom root CA bundle for debugging proxies or MITM inspection |
| `WB_CN_CHAT_UPSTREAM` | Official default | Outbound proxy URL for the China edition |
| `WB_IDENTITY_OS` | Host OS | CLI identity only: override `x-stainless-os` (e.g., `Linux` / `Windows`) |
| `WB_IDENTITY_ARCH` | Host arch | CLI identity only: override `x-stainless-arch` (e.g., `x64` / `arm64`) |
| `WB_IDENTITY_NODE_VERSION` | Official default | CLI identity only: override `x-stainless-runtime-version` |
| `WB_SANITIZE_LOOSE_BILLING` | `0` | Loose billing header fallback: strips blocks resembling billing headers (>= 2 `cc_*=` / `cch=` pairs, <= 400 chars) when strict parsing misses. Off by default after #853; only enable if a client changes field names and drops prefix cache hit rates to zero |
| `WB_MSGSTAT_SHARDS` | `0` | Pin single-shot `/v1/messages` calls to at most N accounts (`0` = off). Keys on *(key, model, system, tools)* so upstream prompt caches stay warm instead of scattering across the whole pool |
| `WB_MSGSTAT_DAILY_SALT` | `1` | Adds a daily date salt to the shard affinity key (`0` keeps affinity across days) |
| `WB_PROXY_CATALOG_REMOTE` | `on` | Master switch for automatic upstream catalog fetching (`/v3/config`). Set to `off` (`0`/`false`/`no`) to stop startup warmups, request-triggered refreshes, daily fallbacks, and model-endpoint fallbacks from hitting upstream, replaying the last archived catalog instead (manual dashboard refresh still works). Useful if your egress IP is being silently dropped by upstream |

If you hit upstream `400 / 11-128`, follow [`docs/TROUBLESHOOTING-11-128.md`](docs/TROUBLESHOOTING-11-128.md) to capture the request identity, minimal repro, and prompt diff before rotating accounts.

If token refresh fails with `invalid_grant` (shown in the dashboard as `refresh token revoked`), note that WorkBuddy and CodeArts refresh tokens are single-use rotating credentials. This usually happens when the same account refreshes simultaneously on multiple machines or alongside the official desktop client. Re-authenticate in the dashboard via QR/OAuth and avoid running keep-alive refresh on the same account across multiple instances.

---

## 5. Main API Endpoints

| Capability | Method | Endpoint | Notes |
|---|---|---|---|
| Chat Completions | `POST` | `/v1/chat/completions` | Standard OpenAI chat endpoint (supports SSE streaming and `reasoning_content`) |
| Responses API | `POST` | `/v1/responses` | OpenAI Responses API (for Codex) |
| Text-to-Speech | `POST` | `/v1/audio/speech` | OpenAI-compatible TTS (WAV / PCM; enable on Media page) |
| Speech-to-Text | `POST` | `/v1/audio/transcriptions` | OpenAI-compatible ASR (multipart; enable on Media page) |
| Model Catalog | `GET` | `/v1/models` | Lists official aligned models for the active realm |
| Image Generation | `POST` | `/v1/images/generations` | Text-to-image / image-to-image (always enabled; routes via media pool) |
| Video Generation | `POST` | `/v1/videos` | Submits async video generation tasks with local queue & idle scheduling |
| Video Status | `GET` | `/v1/videos/<id>` | Polls video task progress and result |
| Video Download | `GET` | `/v1/videos/<id>/content` | Direct MP4 download |
| Watermark Removal | `POST` | `/v1/images/strip-watermark` | Crops bottom watermark margin locally (costs 0 credits; enable in Settings) |
| Embeddings | `POST` | `/v1/embeddings` | OpenAI-compatible embeddings backed by `bge-m3` (enable in Settings) |
| MCP Server | `POST` | `/mcp` | Stateless MCP 2025-06-18 JSON-RPC exposing image/video/watermark tools and read-only preflight tools (`get_credit_balance`, `get_model_remaining`) |
| Health Check | `GET` | `/health` | Gateway status, available account count, and ready model distribution |
| Create Account Auth | `POST` | `/v1/accounts/authorize` | Generates a one-time browser OAuth link for `realm=cn` or `intl` |
| Poll Account Auth | `GET` | `/v1/accounts/authorize/<request_id>` | Checks OAuth completion; writes the account automatically on success |
| List Accounts | `GET` | `/v1/accounts?realm=cn\|intl` | Returns sanitized account entries for the requested realm |

---

## 6. Testing & Verification

Run tests and project tools from the repository root. Set `PYTHONPATH=backend` so imports such as `import wb_settings` resolve. In PowerShell, use `$env:PYTHONPATH = "backend"` in the current session.

```bash
export PYTHONPATH=backend
python -X utf8 tests/run_all.py            # Run all suites
python -X utf8 tests/run_all.py realm      # Run suites matching "realm"
```

- **383 test suites**: 289 Python + 94 JS (`node` must be on `PATH` for JS suites; otherwise they are skipped with a notice).
- `tests/_mobile_check.py` is a standalone Playwright mobile/desktop layout checker (requires Playwright installed separately) and is not part of `run_all.py`.
- `tests/_visual_recent.py` is another manual visual check: it spins up a 1480px-wide synthetic "Recent Requests" fixture, verifies failure badge popovers and filter dropdown queries against `/usage/recent`, and saves screenshots to `wb-visual-recent/` in the system temp directory.
- CI (`.github/workflows/tests.yml`) runs the same command on Ubuntu (Python 3.9 & 3.12) and Windows (Python 3.12). Pushing a `v*` tag also asserts `tag == source version` (exempt for `-ci` dry-run tags).

---

## 7. Changelog

See [**docs/CHANGELOG.md**](https://github.com/niyouqianma/workbuddy2api-hub/blob/main/docs/CHANGELOG.md) for this release and the full version history.

---

## 8. Credits & References

This project builds on protocol research, anti-detection techniques, and engineering work from the following open-source repositories (in no particular order):

### Protocol & Reverse Engineering
- **[Sliverkiss/workbuddy2api](https://github.com/Sliverkiss/workbuddy2api)**: Growth task reverse engineering, device fingerprint derivation (`derive_id`), `Scheduler`, and `reasoning_content` backfilling.
- **[L0NE-6/WorkBuddy-Daily](https://github.com/L0NE-6/WorkBuddy-Daily)**: CN WeChat mini-program event fingerprints and dynamic expert deep-link task models.
- **[88lin/workbuddy-auto-signin](https://github.com/88lin/workbuddy-auto-signin)**: Cat Travel and growth-energy blind-box (Buddy blind-box) lifecycle handling.
- **[linguo2625469/workbuddy2api-panel](https://github.com/linguo2625469/workbuddy2api-panel)**: CN consecutive-login loop and lightweight chat activity reporting.
- **[misakano7545/workbuddy2api-panel](https://github.com/misakano7545/workbuddy2api-panel)**: Go/uTLS bridge, audio compatibility, Responses history replay, and upstream error classification.
- **[Zhengyuuuui/workbuddy2api](https://github.com/Zhengyuuuui/workbuddy2api)**: International edition `11140` ban detection, cooldown avoidance, and troubleshooting checklist.
- **[yuanyuanyuan430/workbuddy2api-hub](https://github.com/yuanyuanyuan430/workbuddy2api-hub)**: International EdgeOne CDN cert-mismatch debugging and graceful activity-reporting fallback.
- **[CangShui/workbuddy-cliproxy-fix](https://github.com/CangShui/workbuddy-cliproxy-fix)** & **[lovingfish/workbuddy-cliproxy](https://github.com/lovingfish/workbuddy-cliproxy)**: Early client proxy fixes and gateway prototypes.
- **[mmqz/cpa-multi-plugins](https://github.com/mmqz/cpa-multi-plugins)**: Multi-plugin management and outbound dispatch structure.
- **[rsfree/xhx2api](https://github.com/rsfree/xhx2api)**: SenseTime Raccoon chat/image protocol, credential refresh, and SSE error handling reference.
- **[aimod-cc/Agent2API](https://github.com/aimod-cc/Agent2API)**: SenseTime Raccoon local desktop credential scan, trusted device binding, and points ledger reference.
- **[ardeyouxipianyi/workbuddy2api](https://github.com/ardeyouxipianyi/workbuddy2api)**: Early CN distribution analysis and outbound User-Agent conventions.

### Tooling & Packaging
- **[aodianjun/workbuddy2api-hub](https://github.com/aodianjun/workbuddy2api-hub)**: OpenWrt router packaging (`.ipk` / `.apk`) and system service scripts.
- **[YTjungle666/workbuddy2api-hub](https://github.com/YTjungle666/workbuddy2api-hub)**: Community-maintained Rust rewrite branch providing a single static binary without Python runtime dependencies.
- **[astral-sh/python-build-standalone](https://github.com/astral-sh/python-build-standalone)**: Standalone Python builds powering the portable Windows package.
- **[deepseek-ai/deepseek-harness](https://github.com/deepseek-ai/deepseek-harness)**: DSH client protocol and prompt fingerprint sanitization reference.

Thanks to everyone who contributed PRs, bug reports, and real-world test samples!

---

## 9. Disclaimer

This project is provided strictly for protocol research and personal development testing, with no commercial service or uptime guarantee. Any account risk, rate limiting, or ban resulting from using an unofficial client is solely the user's responsibility. Please use the official client first.

## Star History

<p align="center">
  <a href="https://star-history.com/#niyouqianma/workbuddy2api-hub&Date">
    <img src="https://api.star-history.com/svg?repos=niyouqianma/workbuddy2api-hub&type=Date" alt="Star History Chart" width="760">
  </a>
</p>
