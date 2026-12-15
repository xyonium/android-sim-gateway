# Android SIM Gateway — 分期路线图（Roadmap）

## 一期（已完成并实机验证）— 免 Root 远程切卡 + 短信网关 + Web 控制台

- [x] **Android 免 Root Agent（`android/`）**
  - 内嵌 `estkme-group/openeuicc` `lpac-jni`（LGPL-2.1），通过非特权 OMAPI + ESTKme Max 自定义 ARA-M 合法访问卡槽
  - 完整支持 **ESTKme Max 双安全元件（SE0 + SE1）**：列出 Profile、一键切卡（带 SIM 重载校验与防空卡保护）、改昵称、LPA 激活码下载
  - 实时短信拦截转发（持久化 `sms_outbox.json` 防丢）、历史短信同步、按卡槽多段短信发送（带回执）
  - 锁屏 24/7 保活：`specialUse` 前台服务 + 连接期 `PARTIAL_WAKE_LOCK` / `WifiLock` + OkHttp 20s 心跳 + 超时 `cancel()` 秒级重连 + 电池白名单与澎湃后台引导
- [x] **FastAPI 服务端 + 零构建中文 WebUI（`server/`）**
  - 5 标签页响应式界面（概览 / eSIM 管理 / 短信 / 通知与保号 / 审计日志），深浅主题自适应
  - 心跳看门狗（45s 标陈旧 / 60s 主动断开）、`sim_lock` 全局并发互斥、SQLite WAL 持久化
  - 通知渠道：Webhook / Telegram Bot / Bark / Nextcloud Talk
  - 基础保号任务：
    - `sms`：定时切卡 → 发指定短信 → 自动切回原卡（超时尽力回切保护）
    - `reminder`：仅通知提醒（不绑定当前手机卡槽/eSIM，支持自定义多行操作指南、指定通知渠道如 Telegram、支持编辑与离线独立运行）
  - 部署形态：支持 Linux Docker Compose、Windows 原生 Python（`run-windows.ps1`）、Windows + WSL2 转发三种方式（先在 Windows + ADB 下开发调试，二期/三期完成后统一移植 Linux 容器）

---

## 二期（已完成并验证）— 免 Root 语音通话转接 + 增强保号机制

### 2.1 免 Root 语音通话控制 & WebRTC 网页软电话（已完成）
- [x] **Android 端实时通话状态与控制（`android/`）**
  - 新增 `READ_CALL_LOG` + `CALL_PHONE` + `ANSWER_PHONE_CALLS` 权限；
  - `CallStateMonitor` + `CallStateTracker` 实时监测来电号码、振铃、摘机、挂断并推送 `call_state` 事件；
  - 支持远程 `call_dial`（按 SIM1/SIM2 卡槽拨号，内置紧急号码拦截）、`call_answer`、`call_hangup`、`get_call_state`；
  - 新增 `MY_PACKAGE_REPLACED` 广播监听，升级覆盖安装 APK 后自动在后台拉起 `GatewayService` 重连。
- [x] **服务端通话中心、可插拔音频桥接与 WebUI 软电话（`server/`）**
  - SQLite v5 新增 `call_logs` 通话记录表（自动记录去电/来电/未接/时长），来电瞬间通过 Telegram / Bark / Nextcloud Talk / Webhook 推送来电号码；
  - `audio_bridge.py` 统一 16kHz 单声道 20ms PCM 桥接抽象，支持 `disabled`、`loopback`（零硬件浏览器麦克风/扬声器/DTMF 环回自测）与 `sounddevice`（Windows 原生 WASAPI USB 声卡 / Linux PipeWire 1.4+ 蓝牙 HFP-HF 16kHz mSBC 零重写复用）；
  - 内置 `aiortc` WebRTC 引擎（`/api/v1/calls/offer`）+ ITU-T Q.23 双音 DTMF 注入（Linux 下同步探测 `org.pipewire.Telephony` D-Bus）；
  - WebUI 新增第 6 个 **「通话」** 标签页（全局来电横幅、来电红点、12 键拨号/DTMF 键盘、WebRTC 语音开关与设备选择、通话记录）。

### 2.2 增强保号机制（已完成）
- [x] **4 种保号类型全覆盖**：`reminder`（仅提醒+自定义多行操作指南+指定渠道）、`sms`（自动切卡发短信）、`micro_data`（蜂窝 `HTTPS HEAD` 微流量，约 3–6 KB）、`call`（短拨号振铃挂断）；
- [x] **长周期定时健壮性**：定时任务失败按 `min(interval, 1 小时)` 自动重试（不跳过 800 天周期），手动测试失败不干扰原定计划；修复「编辑」已保存任务被草稿缓存污染的问题。

---

## 三期（已完成并验证）— PassWall SOCKS5 代理池 + 单机 VoWiFi 整机出口与黑名单排除

- [x] **Android 端保零 PLMN 上报（`android/`）**
  - `SlotInfo` 新增保零 `mcc` / `mnc` 字段（如 Lucky HK `454-00`、3UK `234-20`、1pSIM `310-240`，绝不截断前导零），服务端自动推导 3GPP TS 23.003 `epdg.epc.mncXXX.mccYYY.pub.3gppnetwork.org`（避免 MNC `00` 丢零问题）。
- [x] **PassWall SOCKS5 节点池 + 单机透明网关与黑名单排除（`server/app/egress.py` + `server/egress/entrypoint.sh` + WebUI 第 7 标签页「VoWiFi 出口」）**
  - SQLite v7 新增 `socks_proxies` 表与 `egress_rules.proxy_id`，支持在网页直接管理 PassWall 暴露的多地区 SOCKS5 端口；
  - 内置纯 Python **RFC 1928 SOCKS5 `UDP ASSOCIATE` 真实探活**（验证 UDP 转发能力与延迟，明确提示 PassWall 是否漏开 UDP）；
  - **整机默认走该卡 SOCKS5 + 直连黑名单排除**：自动生成零 Fake-IP 的 `sing-box` 1.12+ 配置（`ip_is_private` 始终直连 + 可选官方 SagerNet `.srs` 规则集 `geosite-cn` / `geoip-cn` / `geosite-google` / `geosite-xiaomi` / `geosite-apple` + 自定义排除域名/CIDR），彻底解决运营商未知 ePDG 域名/Entitlement/硬编码 IP 漏判问题；
  - **自动跟卡 + Fail-Closed**：切 SIM 时自动切换对应 SOCKS5 并原子写入 `data/egress/sing-box.json`；节点 UDP 探活失败且开启 Fail-Closed 时自动降级 `reject` 防泄漏；
  - `docker-compose.yml` 新增可选 `profiles: ["egress"]` 伴随 `sing-box` TPROXY 容器（仅接管设了静态网关的红米手机，零影响全家网络），同时保留 **PassWall 已知 ePDG 域名清单导出**。

---

- [x] **部署与数据迁移工具**：`server/scripts/sync-data.ps1`（SQLite 在线备份 + 本地暂存，跨 9P 安全）与 `run-windows.ps1 -DataDir/-ImportData/-ExportData`，解决 Windows 原生与 WSL/PVE 三处数据目录分叉；`README.md` 内含迁移到 PVE Docker 的完整步骤。

- [x] **手机端部署文档**：`docs/ANDROID-SETUP.md` 固化 HyperOS/estkme 一次性设置流程（三个开发者开关、无线调试配对、`pm grant`、按需窗口、错误对照表、新手机 checklist）。

## 下一步（硬件到货后一站式验收与 Linux 生产移植）

1. **Windows 原生对录线实测**：停止 WSL2 调试服务，在 Windows PowerShell 运行 `server\run-windows.ps1 -OpenFirewall`，实测 `sounddevice` 枚举 `USB PnP Audio Device` 双向 WebRTC 通话与接听；
2. **旁路由实机联动验收**：在 WebUI「VoWiFi 出口」填入家里旁路由 Clash API 地址，导出并加载 `*.pub.3gppnetwork.org` 规则，验证切卡自动切出口 + `VoWiFi (IWLAN)` 注册；
3. **迁移至 PVE Linux Docker（及可选 Debian 13 PipeWire 1.4+ 蓝牙 HFP-HF 无线语音）**：将 `server/` 与 `server/data/` 迁移到 PVE 容器运行 `docker compose up -d --build`，手机 Agent 地址改为 Linux 宿主机 IP，彻底脱离开发机 24×7 稳定运行。
