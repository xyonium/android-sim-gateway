# Android SIM Gateway

基于**未 Root 安卓手机（支持 OMAPI + 可编程 eUICC，实测 Redmi Note 15 / Android 16 / ESTKme Max 双 SE）+ Linux Docker 服务端**的自托管 eSIM 远程切卡与短信网关。

- 不需要 Root / 不解 BL，不影响手机上的金融/银行类 App；
- 手机端只运行极简前台代理（`com.eligw.simgateway`），复杂业务、WebUI、SQLite 持久化、通知推送与保号调度全部运行在服务端。

---

## 目录结构

```text
android-sim-gateway/
├── PROTOCOL.md          # Agent ↔ Server WebSocket v1 协议规范
├── ROADMAP.md           # 一期（已完成）/ 二期 / 三期详细规划
├── android/             # 免 Root Android Agent（Kotlin + OpenEUICC lpac-jni）
│   ├── build-release.sh # 一键单测 + 使用固定 keystore 编译签名 APK
│   └── ...
└── server/              # FastAPI 服务端 + SQLite + 零构建中文 WebUI + Docker Compose
    ├── README.md        # 服务端环境变量与 API 文档
    └── ...
```

---

## 快速上手（一期）

### 1. Android 端准备（一次性）

> **完整步骤见 [`docs/ANDROID-SETUP.md`](docs/ANDROID-SETUP.md)** —— 含 HyperOS 开发者选项三个开关、无线调试配对、
> 一次性 `pm grant`、按需无线调试窗口、常见错误对照表、新手机打勾清单。照着做即可，不用反复试错。

要点速览：

1. 安装签好名的 [`app-release.apk`](android/app/build/outputs/apk/release/app-release.apk)（编译固定复用 `android/gateway-release.jks`，升级覆盖无需重新写 ARA-M）。手机浏览器也可直接打开服务端 `/api/v1/agent/apk` 下载安装（**不需要 ADB**）。
2. 打开 **SIM Gateway Agent** → 点 **复制 SHA-1** → 打开系统 **SIM 卡应用（ESTKme）→ `Privacy` → `ARA-M Hashes`**（旧固件在 `Settings` → `ARA-M SHA1`），选一个全 `0000...` 空位粘贴保存。固定签名 SHA-1：`0acf10bd423cbaeba3779ea01e3ee337166324ad`。
3. 开发者选项：打开 **USB 调试**、**USB 调试（安全设置）**、**USB 安装**、**无线调试**。
   无线调试配对后执行一次 `adb shell pm grant com.eligw.simgateway android.permission.WRITE_SECURE_SETTINGS`
   —— 之后 **「USB 调试（安全设置）」可以关掉**（权限归属 App，不是 shell；实测关掉后仍有效，只有卸载重装才会丢）。
4. 回到 App：
   - 点 **授予权限**（电话、短信、通知）；
   - 点 **电池白名单**（允许忽略电池优化）；
   - 点 **澎湃后台**（小米/红米设为「无限制」+ 开启自启动）；
   - 点 **本地 OMAPI / ESTKme 读卡测试**，确认读出 `SE0 / SE1` Profile 列表。
5. 填入服务端 WebSocket 地址与 Token：
   - **USB 联调**：`adb reverse tcp:8787 tcp:8787`，地址填 `ws://127.0.0.1:8787/ws/agent`；
   - **局域网 Wi-Fi / PVE Docker**：地址填 `ws://<服务端局域网IP>:8787/ws/agent`；
   - 点 **保存并重连** 并打开 **启用网关后台服务**。
6. **无线调试默认关闭**（按需窗口模式）：平时没有 adb 端口暴露；需要升级时在 WebUI 概览页点
   「开启 5 分钟」或「一键安装到手机」，服务端会自动开窗口→装包→**无论成败都关掉窗口**。

### 2. 服务端运行（Linux Docker / Windows 原生 / WSL2 任选一种）

#### 方式 A：Linux / NAS Docker Compose（推荐长期 24×7 部署）
见 [`server/README.md`](server/README.md)：
```bash
cd server
docker compose up -d --build
docker compose logs -f gateway   # 首次启动打印 admin 密码与 Agent Token
```

#### 方式 B：Windows 原生运行（无需 Linux / 无需 WSL2 / 无需 Docker）
适合只有一台常开 Windows 电脑或平板的用户。服务端无 Linux 独占依赖，只需安装 Python 3.10+，在 PowerShell 中运行：
```powershell
cd server
# 首次运行（管理员权限加 -OpenFirewall 可自动放行入站端口 8787）
.\run-windows.ps1 -OpenFirewall
```
脚本会自动创建 `.venv-win` 虚拟环境、安装依赖、打印本机所有局域网 `ws://<LAN-IP>:8787/ws/agent` 地址并启动服务；手机 Agent 直接填该地址即可经局域网 Wi-Fi 连接。

> 如需开机后台常驻，可用 Windows 任务计划程序（Task Scheduler）配置「启动时运行 `server\.venv-win\Scripts\python.exe -m app`（工作目录填 `server\`）」或使用 NSSM 注册为 Windows 服务。

#### 方式 C：Windows + WSL2（适合开发调试）
如果服务端跑在 WSL2 中，需要从同局域网手机连入时，在 **Windows 管理员 PowerShell** 转发端口（把 `<WSL2_IP>` 替换为 WSL2 `hostname -I` 的 IP）：
```powershell
netsh interface portproxy add v4tov4 listenaddress=0.0.0.0 listenport=8787 connectaddress=<WSL2_IP> connectport=8787
New-NetFirewallRule -DisplayName "Android SIM Gateway 8787" -Direction Inbound -Protocol TCP -LocalPort 8787 -Action Allow
```
测试完清理规则：
```powershell
netsh interface portproxy delete v4tov4 listenaddress=0.0.0.0 listenport=8787
```

#### 数据目录与迁移（重要）

服务端的全部状态（短信、eSIM 档案缓存、保号任务、通知渠道、VoWiFi SOCKS5 节点）都在**一个 SQLite 文件**里：`gateway.db` + `config.json`（密钥）+ `egress/sing-box.json`。三种运行方式存放位置不同：

| 运行方式 | 数据目录 |
| --- | --- |
| Linux / NAS Docker | `<repo>/server/data`（挂载到容器 `/data`） |
| **Windows 原生** | `%LOCALAPPDATA%\android-sim-gateway\data` |
| WSL2 调试 | `<repo>/server/data` |

> **为什么 Windows 原生不能直接用仓库里的 `server/data`？** 因为仓库常在 `\\wsl.localhost\...` 的 9P 网络共享上，而 Windows 版 SQLite 在 9P 上**无法使用 WAL 模式**（会报 `database is locked`，甚至静默生成 0 字节库）。所以原生运行时数据落在本地 NTFS，首次启动会自动从仓库那份播种一次。

移动数据用 [`server/scripts/sync-data.ps1`](server/scripts/sync-data.ps1)（内部用 SQLite 在线备份 API + 本地暂存，因此跨越 9P 共享也安全，并会自动给目标库留时间戳备份）：

```powershell
cd \\wsl.localhost\Ubuntu\home\<user>\chat\android-sim-gateway\server

# 备份到任意目录
.\scripts\sync-data.ps1 -Direction toPath -Target 'D:\backup\sim-gateway'

# 从备份恢复
.\scripts\sync-data.ps1 -Direction fromPath -Target 'D:\backup\sim-gateway'

# 把「Windows 线上数据」写回仓库 server/data（Docker / PVE 迁移前必做）
.\scripts\sync-data.ps1 -Direction toRepo

# 反过来：用仓库数据覆盖 Windows 本地
.\scripts\sync-data.ps1 -Direction fromRepo
```

`run-windows.ps1` 也内置了同样的能力：`-DataDir <目录>` 指定数据位置、`-ImportData <目录>` 导入、`-ExportData <目录> -ExportOnly` 仅导出。启动时会打印实际生效的 `DATA_DIR` 与 DB 大小/最后写入时间，避免搞错用的是哪一份库。

**迁移到 PVE Linux Docker 的完整步骤**：
1. 停掉 Windows 服务端（Ctrl+C 或结束 python 进程）；
2. `.\scripts\sync-data.ps1 -Direction toRepo`（把线上数据写回 `server/data`）；
3. 把整个 `server/` 目录拷到 Linux 宿主（含 `data/`）；
4. `docker compose up -d --build`；
5. 校验：`curl http://<host>:8787/api/v1/health`，再打开 WebUI 确认短信条数、保号任务、通知渠道、SOCKS5 节点都在；
6. 手机 Agent 的地址改成 `ws://<Linux宿主IP>:8787/ws/agent`。

---

## 通知渠道配置指南

在 WebUI 的 **「通知与保号」→「+ 新增通知渠道」** 中配置，支持分别勾选 **收到短信推送** 与 **保号结果推送**，并可点击 **测试** 立即验证。

> **局域网内网目标提示**：服务端默认开启 SSRF 防护，拒绝向 `127.0.0.1` / `192.168.x.x` / `10.x.x.x` 发送通知。如果要推送到内网自建的 Nextcloud Talk、Bark、Gotify、Home Assistant 或 Webhook，请在服务端 `.env` 中设置：
> ```env
> GATEWAY_ALLOW_PRIVATE_NOTIFY_TARGETS=1
> ```

### 1. Telegram Bot（最推荐，2 分钟搞定）
1. 在 Telegram 搜索 **`@BotFather`**，发送 `/newbot`，按提示起名字后拿到 **`Bot Token`**（形如 `123456789:AAH...`）。
2. 打开你刚创建的机器人对话，点 **Start**（发一条任意消息激活会话，否则机器人无法主动给你发消息）。
3. 获取你的 **`Chat ID`**：
   - 方法 A：搜索 **`@userinfobot`** 发任意消息，返回里的 `Id` 数字就是你的 Chat ID；
   - 方法 B：浏览器访问 `https://api.telegram.org/bot<你的BotToken>/getUpdates`，在返回 JSON 的 `message.chat.id` 中查看。
4. 在 WebUI 新增渠道：
   - 类型选 **Telegram Bot**；
   - 填入 `Bot Token` 和 `Chat ID`（若需走自建反代，可修改 `API Base`，默认 `https://api.telegram.org`）；
   - 保存后点 **测试**，手机 Telegram 立即收到测试消息即成功。

### 2. Bark（iOS 强提醒极简方案）
1. iPhone 安装 Bark App，打开首页即可看到推送地址 `https://api.day.app/<你的DeviceKey>/`。
2. 在 WebUI 新增渠道，类型选 **Bark**，填入 `Device Key`（如用自建 Bark 服务可修改 `Server` 地址），保存并测试。

### 3. Nextcloud Talk
1. 在 Nextcloud 网页版进入目标群聊/私聊，复制浏览器 URL 最后一段作为 **`Room Token`**（如 `https://nc.example.com/call/abc12345` 中的 `abc12345`）。
2. 在 Nextcloud「个人设置 → 安全 → 设备与会话」创建一个专用 **应用密码（App Password）**。
3. 在 WebUI 新增渠道，类型选 **Nextcloud Talk**，填入 `服务器地址`、`用户名`、`应用密码`、`Room Token`，保存并测试（内网 Nextcloud 需开启 `GATEWAY_ALLOW_PRIVATE_NOTIFY_TARGETS=1`）。

### 4. 通用 Webhook（可对接飞书 / 钉钉 / 企业微信 / ntfy / Home Assistant / 自建脚本）
- 服务端会向填写的 `URL` 发送 `HTTP POST`（`Content-Type: application/json`），请求体格式：
  ```json
  {
    "event": "sms",
    "title": "收到短信 (SIM1)",
    "message": "发件人: +15551234567\nYour code is 123456",
    "ts": 1796091000000
  }
  ```
- **适合对接的对象**：
  - 自建接收脚本 / n8n / Node-RED / Home Assistant Webhook 自动化；
  - 任何接受标准 JSON POST 的转发桥（如自建小脚本再转飞书/钉钉/企业微信/PushPlus，因为各 IM 平台的 JSON 字段名各不相同，如飞书要 `msg_type/content.text`、企业微信要 `text.content`）。

---

## 语音通话与 VoWiFi 出口配置（二期 / 三期）

### 1. 网页语音软电话（二期 B）
- **零硬件自测**：在 WebUI **「通话」** 页选择后端 `环回自测 (Loopback)` → 保存配置 → 点 **开启网页语音**，可点击 **测试提示音** 或对麦说话（约 360ms 回声）验证 WebRTC 链路。
- **Windows + 对录线 / USB 声卡测试**：WSL2 无法直接访问 Windows 物理声卡，请先停掉 WSL2 服务，在 **Windows PowerShell** 中运行 `server\run-windows.ps1 -OpenFirewall`，然后在「通话」页选 `宿主机声卡 / 蓝牙 HFP (sounddevice)`，即可选到 `USB PnP Audio Device` 等真实声卡。
- **Linux 生产环境（Debian 13 + PipeWire 1.4+ 蓝牙 HFP-HF 无线语音）**：
  - 在无桌面 Linux 主机上安装 PipeWire ≥ 1.4 与 WirePlumber，写入 `~/.config/wireplumber/wireplumber.conf.d/50-headless-bt.conf`：
    ```conf
    wireplumber.profiles = {
      main = { monitor.bluez.seat-monitoring = disabled }
    }
    monitor.bluez.properties = {
      bluez5.roles = [ hfp_hf ]
      bluez5.hfphsp-backend = "native"
      bluez5.enable-msbc = true
    }
    ```
  - 用 `bluetoothctl` 与红米手机配对连接后，在 WebUI「通话」页把 `sounddevice` 输入/输出指向 `bluez_input.*` / `bluez_output.*` 即可实现无线 16kHz 双向通话。
- **局域网/公网麦克风权限提示**：浏览器只在 `HTTPS` 或 `http://127.0.0.1` 下开放麦克风，远程访问请配反代 HTTPS 或 Tailscale HTTPS。

### 2. VoWiFi 按卡指定代理出口（三期 · PassWall SOCKS5 + 整机分流黑名单）
- **核心思路**：不改 OpenWrt 全家总出口、不在 OpenWrt 装 mihomo；仅在 OpenWrt **PassWall → Socks 配置** 为常用地区节点各开一个局域网 SOCKS5 端口（允许局域网访问并开启 **UDP**）。
- **单机接管方式（零额外硬件、保持原生 `TRANSPORT_WIFI` VoWiFi）**：
  - 在 Linux 服务器启动附带的轻量 `egress` 伴随容器（`docker compose --profile egress up -d`，仅 ~20MB 内存，只处理目标红米手机流量）；
  - 在红米 Wi-Fi 设置里改为 **静态 IP**，默认网关与 DNS 填这台 Linux 网关 IP（家里其他设备仍走 PassWall，零影响）。
- **网页配置步骤**（WebUI **「VoWiFi 出口」** 标签页）：
  1. 在 **PassWall SOCKS5 节点池** 添加各个地区 SOCKS5 入口（如 `192.168.1.10:1081` 香港 / `1082` 美国 / `1083` 英国），点 **UDP 探活**（实测 RFC 1928 `UDP ASSOCIATE`，验证是否能承载 VoWiFi UDP 500/4500）；
  2. 在 **按卡自动切出口规则** 为每张卡（自动识别保零 `MCC-MNC`）绑定一个 SOCKS5 节点与 **Fail-Closed**（节点 UDP 探活失败自动 `reject` 防泄漏）；
  3. 在 **直连排除黑名单** 勾选要排除的常规大流量（基于 [`v2fly/domain-list-community`](https://github.com/v2fly/domain-list-community) 编译的官方 SagerNet `.srs` 规则集：`geosite-cn + geoip-cn`、`geosite-google`、`geosite-xiaomi + geosite-apple`，加上局域网私有 IP 始终直连与自定义排除列表）；其余所有流量（含未知运营商 ePDG / Entitlement / 硬编码 IP）全部走该卡绑定的 SOCKS5；
  4. 点击 **立即应用配置** 自动生成零 Fake-IP 的 `data/egress/sing-box.json` 并热重载伴随容器；也可点击 **查看/导出配置** 直接导出 **PassWall 已知 ePDG 域名清单**。

---

## 注意事项（HyperOS / ESTKme Max）

1. **切勿在手机系统设置里点「关闭 SIM 卡」**：Android 识别到 eUICC 标记后可能导致卡槽无法重新打开；建议只在我们的 WebUI 或 ESTKme STK 菜单中切换 Profile。
2. **切勿禁用最后一张启用的 Profile**：至少保持一张卡处于启用状态，否则 OMAPI 可能无法发现卡槽（需要插 USB 读卡器恢复）。
3. **固定签名证书妥善备份**：请保留 `android/gateway-release.jks` 与 `android/keystore.properties`（已加入 `.gitignore`），只要一直使用这把证书签名，更新 App 永远不需要重新写入 ARA-M。

## 许可与第三方组件

- 本项目代码：MIT（见 [`LICENSE`](LICENSE)）。
- `android/lpac-jni/` 为上游 `estkme-group/openeuicc` 的 `libpac-jni` 源码（**LGPL-2.1**，`lpac/euicc/**` 为
  `LGPL-2.1-only OR LicenseRef-ESTKME-Commercial`），`cjson` / `cjson-ext` / `dlfcn-win32` 为 MIT。
  仅 `cjson`、`cjson-ext`、`lpac/euicc`、`lpac-jni` 被编译（见 `lpac-jni.mk`），未被编译的 AGPL-3.0 目录不参与分发。
  重新分发含其编译产物的 APK 时请遵守 LGPL-2.1（保留源码与许可声明、允许替换库）。
- 各子目录内保留原始 `LICENSE` / 许可证头。

