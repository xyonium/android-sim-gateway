# android-sim-gateway — server

FastAPI 服务端：Android SIM Agent（`PROTOCOL.md` v1）的 WebSocket 中继、eSIM 远程切卡、
短信网关、通知渠道与保号调度，附带零构建的单页中文 WebUI。

## 功能

| 模块 | 说明 |
| --- | --- |
| Agent Hub | `WS /ws/agent?token=…`，token 校验（query 或 `Authorization: Bearer`，访问日志中自动脱敏为 `token=***`）、`hello`/`status`/`ping`↔`pong`、UUID 关联 RPC `send_command()`（默认 45s，`enable_profile` 90s，`download_profile` 300s）、断线/超时/Agent 错误分别映射为 503/504/502 |
| 心跳与陈旧检测 | uvicorn `ws_ping_interval/timeout=20s`；45 秒无心跳 → `agent_stale`（指令立即失败并提示唤醒手机）；10 秒看门狗，60 秒无消息以 `4002` 关闭连接 |
| SIM 互斥 | 切卡 / 下载 / 保号 / 发短信 共用 `hub.sim_lock`，忙时立即返回 `409 {"code":"SIM_BUSY"}` |
| SQLite | `DATA_DIR/gateway.db`（默认 `./data/`，Docker `/data`），WAL 模式；短信去重、eSIM 档案缓存、通知渠道、保号任务与运行历史、审计日志、会话 |
| WebUI | `/` → `static/`，7 个标签页：概览 / eSIM 管理 / 短信 / 通话 / VoWiFi 出口 / 通知与保号 / 审计日志；深色/浅色、移动端自适应 |
| WebUI 事件 | `WS /ws/ui`（需登录会话）推送 `status`、`sms_received`、`sms_sent`、`audit` 等事件 |
| 通知 | Webhook / Telegram Bot / Bark / Nextcloud Talk，支持短信与保号事件开关、测试发送、失败信息记录 |
| 保号：自动发短信 (`sms`) | 定时任务：切到保号卡 → 等待联网 → 发短信 →（可选）切回原卡；记录每一步到运行历史与审计 |
| 保号：仅通知提醒 (`reminder`) | 卡不在本机时使用：**不占用 `sim_lock`、不需要 Agent 在线、不切卡不发短信**，到点把自定义「保号操作指南」推送到指定通知渠道（不指定则发给所有已启用的保号渠道） |
| Phase 3：VoWiFi 出口 | 单机透明网关：手机改为「静态 IP」并指向本机 → `sing-box` sidecar 接管这台手机的全部流量（含 IKEv2 UDP 500/4500）→ 按当前 SIM 的 `MCC-MNC` 自动走 OpenWrt **PassWall SOCKS5** 节点；Fail-Closed、零 Fake-IP，详见下方《VoWiFi 出口网关》 |

## 本地运行

```bash
cd server
uv venv --python 3.10 .venv && source .venv/bin/activate      # 或 python3 -m venv .venv
pip install -r requirements.txt
python -m app                    # 监听 0.0.0.0:8787
# 可选：PORT=9000 DATA_DIR=./data GATEWAY_ADMIN_PASSWORD=xxx python -m app
```

首次启动若未设置 `GATEWAY_ADMIN_PASSWORD` / `GATEWAY_AGENT_TOKEN`，会随机生成并在启动日志中
**打印一次**，同时写入 `data/config.json`（权限 0600）。之后重启沿用该值；环境变量始终优先。

- WebUI：<http://127.0.0.1:8787/>
- API 文档：<http://127.0.0.1:8787/api/docs>
- 健康检查：`GET /api/v1/health`（免登录）
- Agent 连接：`ws://<LAN-IP>:8787/ws/agent?token=<AGENT_TOKEN>`，或 USB `adb reverse tcp:8787 tcp:8787` 后用 `ws://127.0.0.1:8787/ws/agent`

## Docker

```bash
cd server
cp .env.example .env                       # 可选：填入密码 / token
docker compose up -d --build
docker compose logs -f gateway             # 首次启动在此查看生成的凭据
```

`./data` 挂载到容器 `/data`（数据库 + `config.json`）。容器以非 root（uid 10001）运行，
内置 `HEALTHCHECK`。备份 = 复制 `./data`。

### Windows 原生运行的数据目录

Windows 版 SQLite 无法在 `\\wsl.localhost\...` 这类 9P 网络共享上使用 WAL（会 `database is locked`），
因此原生运行的线上数据库存放在 **`%LOCALAPPDATA%\android-sim-gateway\data`**，与仓库里的
`server/data` 是**两份**。移动/备份/迁移请用：

```powershell
.\scripts\sync-data.ps1 -Direction toRepo            # 线上数据 -> 仓库 server/data（PVE/Docker 迁移前）
.\scripts\sync-data.ps1 -Direction toPath -Target 'D:\backup\sim-gateway'
```

或用 `run-windows.ps1 -DataDir <目录> / -ImportData <目录> / -ExportData <目录> -ExportOnly`。
脚本用 SQLite 在线备份 API 并在本地 NTFS 暂存，所以跨 9P 共享也是安全一致的。

## Windows 原生部署（无 Linux / 无 Docker / 无 WSL2）

服务端纯 Python 实现，无 POSIX 独占依赖，可直接在 Windows 10/11（Python 3.10+）运行：

```powershell
cd server
# 自动建 .venv-win、装依赖、放行防火墙 8787 端口、打印局域网 WS 地址并启动
.\run-windows.ps1 -OpenFirewall
# 若需向内网地址发通知（如本地 Nextcloud/Bark），追加 -AllowPrivateNotify
```

- WebUI：<http://127.0.0.1:8787/>（局域网其他设备访问 `http://<Windows局域网IP>:8787/`）
- Agent 地址：`ws://<Windows局域网IP>:8787/ws/agent`
- 长期无人值守：可在 Windows **任务计划程序** 创建开机任务，执行 `server\.venv-win\Scripts\python.exe`、参数 `-m app`、起始目录设为 `server`（或使用 [NSSM](https://nssm.cc/) 注册为 Windows 服务）。

> 若跑在 **WSL2** 内供局域网手机连接，请在管理员 PowerShell 中添加 `netsh interface portproxy` 转发到 WSL2 IP 并放行 TCP 8787 防火墙（详见根目录 `README.md`）。

## 配置项（环境变量）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `DATA_DIR` | `./data` | 数据库与 `config.json` 所在目录 |
| `DATABASE_PATH` | `$DATA_DIR/gateway.db` | 自定义 SQLite 路径 |
| `GATEWAY_ADMIN_PASSWORD` | 自动生成 | WebUI 密码（同时可作为 `X-Admin-Token`） |
| `GATEWAY_AGENT_TOKEN` | 自动生成 | Agent 连接令牌 |
| `GATEWAY_SESSION_SECRET` | 自动生成 | 会话 cookie HMAC 密钥 |
| `GATEWAY_SESSION_TTL_SECS` | `604800` | 会话有效期 |
| `GATEWAY_PUBLIC_URL` | 请求 Host | 概览页显示的 Agent WS 地址前缀 |
| `GATEWAY_KEEPALIVE_POLL_SECS` | `30` | 保号调度器检查间隔 |
| `GATEWAY_SMS_BACKFILL_MAX_PAGES` | `20` | 历史短信回补（`full=true`）单次最多拉取的页数（限幅 `1..200`） |
| `GATEWAY_ENABLE_SCHEDULER` | `1` | 是否启用保号后台调度 |
| `GATEWAY_ALLOW_PRIVATE_NOTIFY_TARGETS` | `0` | 允许通知渠道指向内网地址（默认阻断 SSRF） |
| `GATEWAY_TRUSTED_PROXIES` | `127.0.0.1` | 信任 `X-Forwarded-*` 的反向代理地址（逗号分隔；**不再默认 `*`**，否则任何客户端都能伪造 IP 绕过登录限流） |
| `GATEWAY_ADB_PATH` | `adb` | `adb` 可执行文件路径（按 `PATH` 解析；设为空字符串则禁用） |
| `GATEWAY_AGENT_APK` | `agent.apk` | 供下载/远程安装的 Agent APK 路径（默认 `<server dir>/agent.apk` 存在时启用，否则为 `None`） |
| `GATEWAY_ALLOW_ADB_UPDATE` | `false` | 是否允许通过 `POST /api/v1/agent/update` 执行远程 `adb install -r`（需显式开启） |
| `GATEWAY_ADB_UPDATE_TIMEOUT` | `180` | 远程 ADB 升级总超时秒数（限幅 `30..600`） |
| `PORT` / `HOST` | `8787` / `0.0.0.0` | 监听地址 |
| `TZ` | — | 时区（compose 中为 `Asia/Shanghai`） |

## API 摘要（均需登录：会话 Cookie / `X-Admin-Token` / `Bearer`）

```
GET    /api/v1/status                      # 在线状态、设备、SHA-1、卡槽、档案缓存摘要
POST   /api/v1/status/refresh              # → agent get_status
GET    /api/v1/esim/profiles?slot_index=0  # → agent list_profiles（缓存）
POST   /api/v1/esim/enable                 # {slot_index, se_index, iccid}
POST   /api/v1/esim/nickname               # {slot_index, se_index, iccid, nickname}
POST   /api/v1/esim/download               # {slot_index, se_index, activation_code, confirmation_code}
GET    /api/v1/sms?slot_index=&direction=&search=&limit=&offset=
POST   /api/v1/sms/sync                    # {limit, since_ts, before_ts, before_id, full} 增量同步或复合游标历史回补（回补模式收件默认标为已读）
POST   /api/v1/sms/send                    # {slot_index, to, body}
GET|POST|PATCH|DELETE /api/v1/notifications[/{id}]
POST   /api/v1/notifications/{id}/test
GET|POST|PATCH|DELETE /api/v1/keepalive[/{id}]   # {task_type: "sms"|"reminder", ...}
POST   /api/v1/keepalive/{id}/run          # reminder 任务不受 SIM 互斥/离线限制
GET    /api/v1/keepalive/{id}/runs
GET    /api/v1/audit?category=&status=&limit=&offset=
GET    /api/v1/calls/status                # Phase 2B 通话状态
GET    /api/v1/egress/status               # 出口网关：config/proxies/rules/active_target
POST   /api/v1/egress/config               # {mode, manual_proxy_id, bypass_*, lan_dns, …}
GET|POST|PATCH|DELETE /api/v1/egress/proxies[/{id}]       # PassWall SOCKS5 节点池
POST   /api/v1/egress/proxies/{id}/probe   # 真实 RFC 1928 TCP + UDP ASSOCIATE 探活
GET|POST|PATCH|DELETE /api/v1/egress/rules[/{id}]         # 按卡（PLMN → 节点）规则
POST   /api/v1/egress/rules/{id}/probe     # ePDG DNS + UDP 4500 诊断
POST   /api/v1/egress/apply                # 立即生成并原子写入 sing-box.json
GET    /api/v1/egress/export?format=sing-box|passwall
GET    /api/v1/egress/presets
GET    /api/v1/agent/adb                   # → agent get_adb_wifi，附带 adb connect/install/grant 命令与 APK 元数据
POST   /api/v1/agent/adb                   # {enabled, rediscover?} → agent set_wireless_adb
GET    /api/v1/agent/apk                   # 下载 Agent APK（需管理员登录）
POST   /api/v1/agent/update                # 仅 GATEWAY_ALLOW_ADB_UPDATE=1 时可用：adb connect + install -r
```

## VoWiFi 出口网关

Android 原生 VoWiFi（IWLAN）的 IKEv2/IPsec 走 **UDP 500 + UDP 4500**，且由 modem 栈发出——
只有改变手机的网络路径才能引导它。本项目为**一台手机**单独设一个透明网关：

```
┌─────────┐  静态 IP：网关 + DNS = 本机
│ Android │───────────┐
└─────────┘           ▼
                ┌──────────────┐        ┌────────────────────────────┐
                │ sing-box     │──────▶ │ OpenWrt PassWall SOCKS5     │
                │ TPROXY / TUN │ +UDP   │ 192.168.1.10:1081 (香港) │
                └──────────────┘        │ :1082 美国 / :1083 英国 …   │
                                        └────────────────────────────┘
```

* **只接管这台手机**：家里的其它设备完全不受影响，`TRANSPORT_WIFI` 保持原样，原生 VoWiFi 照常工作。
* **永远直连**：`ip_is_private` 内网流量 → `direct`（Agent WebSocket / SSH / NAS 绝不受影响）。
* **直连排除黑名单**：`geosite-cn` + `geoip-cn`、`geosite-google`、`geosite-xiaomi` + `geosite-apple`
  三组开关（SagerNet 官方 `.srs` 规则集，7 天自动更新，经当前节点下载），外加自定义域名 / CIDR。
* **其余全部**（`route.final`）走**当前 SIM 的 PassWall SOCKS5 节点**，DNS 为**真实 IP**（零 Fake-IP）。
* **Fail-Closed**：节点 UDP 探活失败 / 未绑定节点 → `action: "reject"`，绝不把 VoWiFi 泄漏到错误国家。
* **自动跟卡**：Agent 的 `hello` / `status` 里 `MCC-MNC` 变化 → 自动重写 `data/egress/sing-box.json` 并触发 reload。

### 部署

```bash
# 1. 启动网关 + 出口 sidecar（sidecar 需要 host 网络 + NET_ADMIN 做 TPROXY）
docker compose --profile egress up -d
#    gateway 写入 ./data/egress/sing-box.json（0600）与 active.json
#    egress  监听文件变化 → SIGHUP 让 sing-box 热加载（不中断已建立的 IKEv2 关联）

# 2. WebUI「VoWiFi 出口」：添加 PassWall SOCKS5 节点 → UDP 探活 → 建按卡规则 → 启用

# 3. 手机：Wi-Fi → 当前网络 → 静态 IP，网关与 DNS 都填本机 LAN IP（如 192.168.1.50）
```

sidecar 环境变量（`docker-compose.yml` 的 `egress` 服务）：`GATEWAY_IP`（本机 LAN IP，留空自动探测）、
`PHONE_IP`（只抓这一台手机，强烈建议设置）、`LAN_IFACE`、`EGRESS_TPROXY_PORT`、`EGRESS_INBOUND_MODE`。

> **PassWall 侧**：每个国家节点开一个 Socks 监听，并**勾选 UDP**——`POST /api/v1/egress/proxies/{id}/probe`
> 会用真实 RFC 1928 握手验证「TCP 可达 + `UDP ASSOCIATE` 可用 + 经中继的 DNS 有回应」，
> 只看 TCP 或 Fake-IP 的检测会漏掉最常见的 VoWiFi 失败原因。
> 不想整机接管时，`GET /api/v1/egress/export?format=passwall` 可导出已知 ePDG 域名清单直接粘进 PassWall 分流。

## 测试

```bash
cd server
.venv/bin/pytest -q          # 308 passed
```

`tests/test_server.py` 包含一个严格遵循 PROTOCOL.md 的模拟 Android Agent，覆盖登录鉴权、
Agent 握手/心跳/断线、双 SE（ESTKme Max）`list_profiles`/`enable_profile`、短信同步与发送、
短信去重、通知渠道 CRUD 与 Webhook 派发（mock HTTP）、保号任务 CRUD 与手动执行全流程、
保号 `reminder` 类型（Agent 离线时推送操作指南、指定渠道投递、无渠道时失败、
PATCH 编辑指南/切换类型）、v1→v3 与 v2→v3 数据库迁移、后台调度器、审计日志、
Phase 3 单机 VoWiFi 出口网关（SOCKS5 节点池、真实 RFC 1928 UDP ASSOCIATE 探活、
Fail-Closed 解析、sing-box 规则集生成、SIM 切换自动写入配置、PassWall 导出）、配置持久化等。

## 手机端无线调试与远程升级（ADB）

- **一次性权限**：手机端通过 `adb_wifi_enabled` 开关无线调试需要 `WRITE_SECURE_SETTINGS`，可通过 USB 执行一次 `adb shell pm grant com.eligw.simgateway android.permission.WRITE_SECURE_SETTINGS` 授予。
- **随机端口**：Android 无线调试端口在每次开关或重启后都会变化，服务端从不缓存端口，每次升级都会实时向手机端查询 `ip:port`。
- **HyperOS 注意事项**：小米 / Redmi HyperOS 手机执行远程 `adb install -r` 需在「开发者选项」中开启「通过 USB 安装」。
- **安全开关**：远程安装为高权限操作，默认关闭（`GATEWAY_ALLOW_ADB_UPDATE=false`）；需设置 `GATEWAY_ALLOW_ADB_UPDATE=1` 才会放行 `POST /api/v1/agent/update`。
- **按需窗口模式**：`POST /api/v1/agent/adb` 支持 `ttl_seconds`（`0..3600`，默认 `0`）；WebUI「开启 5 分钟」发送 `ttl_seconds=300`。`POST /api/v1/agent/update` 在无线调试关闭或端口未知时自动发送 `set_wireless_adb {enabled:true, rediscover:true, ttl_seconds:300}` 并轮询 `get_adb_wifi`（最多约 15 秒）获取端口，执行 `adb connect` + `adb install -r` 后在 `finally` 中始终发送 `{enabled:false}` 关闭窗口并返回 `window_opened` / `window_closed`。
