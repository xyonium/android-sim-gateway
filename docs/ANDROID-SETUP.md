# 手机端一次性设置指南（HyperOS / MIUI · 无 root）

这份文档是「新手机从零到可用」的完整流程，按顺序照着做即可，**不需要反复试错**。
已在 **Redmi Note 15 · HyperOS 3.0 · Android 16 · 未 root** 上实测通过。

> 涉及的三类「权限/开关」不是一回事，先看懂这张表再动手：
>
> | 项 | 作用 | 需要一直开着吗 |
> | --- | --- | --- |
> | **USB 调试** | 允许电脑通过 adb 连接（USB） | 不用，用完可关 |
> | **USB 调试（安全设置）** | 允许 adb shell 执行 `pm grant` / 写 secure settings | **只在 `pm grant` 那一次需要**，之后可关（权限不会收回，实测） |
> | **USB 安装** | 允许 adb 安装 APK（否则 `INSTALL_FAILED_USER_RESTRICTED`） | 用 adb 装包时需要 |
> | **无线调试** | 开一个 adb 端口（TLS + 配对码） | **默认关**，按需临时开（见下文「按需窗口」） |
> | **App 的 `WRITE_SECURE_SETTINGS`** | App 自己开/关无线调试 | 一次性 `pm grant`，**重启/覆盖升级都在，卸载才丢** |

---

## 0. 准备

- 手机已开机、能读 SIM（eSTKme 卡插好）
- 服务端已运行，记下地址，例如 `http://192.168.1.50:8787`
- 一台电脑 + `adb`（Windows 下 `adb.exe` 一般在平台工具包或模拟器自带目录里）

---

## 1. 安装 APK（两条路，任选）

### A. 手机浏览器直接下载（**不需要 ADB**）
手机浏览器打开：

```
http://<服务端IP>:8787/api/v1/agent/apk
```

下载后点安装，按提示允许「安装未知应用」即可。

> 该接口需要 WebUI 登录（先在同一浏览器登录 WebUI，再打开下载链接）。

### B. 电脑 `adb install`（需要 USB 调试或无线调试已开）
```bash
adb install -r app-release.apk
```
> HyperOS 需要先在开发者选项里打开 **「USB 安装」**，否则报 `INSTALL_FAILED_USER_RESTRICTED`。

---

## 2. 打开开发者选项

设置 → 我的设备 → 全部参数与信息 → 连点「OS 版本」7 次 → 提示已进入开发者模式。
（路径也可能是：设置 → 更多设置 → 开发者选项）

在开发者选项里打开：

- [ ] **USB 调试**
- [ ] **USB 调试（安全设置）** ← 可能要求登录小米账号 + 插 SIM 卡；**只在下文第 3 步需要**
- [ ] **USB 安装** ← 用 adb 装包时需要
- [ ] **无线调试** ← 配对/按需升级时需要

> ⚠️ **小米安全中心的病毒扫描会自动关掉开发者选项** → 一关 adb 全废。请在安全中心里把开发者选项/本 App 加白名单，或不要用安全中心做扫描。

---

## 3. 一次性授权：`pm grant`（整份文档最关键的一步）

`Android 11+` 的无线调试是 **TLS + 配对码**，配对一次后电脑的 adb key 会留在手机里，之后 `adb connect` 即可。

1. 手机：设置 → 开发者选项 → **无线调试** → 打开
2. 记下「IP 地址和端口」，例如 `192.168.1.20:40171`（这是**连接端口**）
3. 如尚未配对：点「**使用配对码配对设备**」，会显示 **6 位配对码** + **另一个端口**（这是**配对端口**，和连接端口不同）
4. 电脑执行（把 IP/端口/码换成你的）：

```bash
# 1) 配对（只需要一次）
adb pair 192.168.1.20:<配对端口> <6位配对码>

# 2) 连接（连的是「IP 地址和端口」那个）
adb connect 192.168.1.20:<连接端口>

# 3) 一次性授权
adb shell pm grant com.eligw.simgateway android.permission.WRITE_SECURE_SETTINGS

# 4) 校验
adb shell dumpsys package com.eligw.simgateway | findstr WRITE_SECURE_SETTINGS
# 期望看到： android.permission.WRITE_SECURE_SETTINGS: granted=true
```

> **为什么一定要「USB 调试（安全设置）」**：HyperOS 关闭它时，adb shell（uid 2000）会被收回
> `GRANT_RUNTIME_PERMISSIONS` / `WRITE_SECURE_SETTINGS`，`pm grant` 会报：
> `SecurityException: grantRuntimePermission: Neither user 2000 nor current process has android.permission.GRANT_RUNTIME_PERMISSIONS.`
> 打开后再执行即成功。

5. **授权成功后，可以把「USB 调试（安全设置）」关回去**——实测关了以后 `granted=true` 仍在、远程开关仍可用。USB 调试、无线调试也都可以关。

> ⚠️ 唯一例外：**卸载重装 App 会丢授权**（覆盖安装 `adb install -r` 不会丢）。
> 到时候再临时打开一次「USB 调试（安全设置）」重跑一次 `pm grant` 即可。

---

## 4. 手机端 App 内设置

打开 **SIM Gateway Agent**，按顺序：

1. 点 **复制 SHA-1** → 打开系统 **SIM 卡应用（ESTKme）** → `Privacy` → `ARA-M Hashes`
   （旧固件在 `Settings` → `ARA-M SHA1`）→ 选一个全 `00000000...` 的空位 → 粘贴保存
   - 固定签名 SHA-1：`0acf10bd423cbaeba3779ea01e3ee337166324ad`
   - ARA-M 是按**证书 DER** 匹配的，APK 覆盖升级不用重写
2. 回 App：点 **授予权限**（电话、短信、通知）
3. 点 **电池白名单**（允许忽略电池优化）
4. 点 **澎湃后台**：省电策略设「无限制」+ 开启自启动（HyperOS 必须）
5. 点 **本地 OMAPI / ESTKme 读卡测试**，确认能读出 `SE0 / SE1` 的 Profile 列表
6. 填入服务端 WebSocket 地址与 Token：
   - **USB 联调**：电脑先 `adb reverse tcp:8787 tcp:8787`，手机填 `ws://127.0.0.1:8787/ws/agent`
   - **局域网 Wi-Fi**：填 `ws://<服务端IP>:8787/ws/agent`
7. 点 **保存并重连** → 打开 **启用网关后台服务**

> **不要做的事**：不要把 eSTKme 的卡槽在系统设置里禁用；不要禁用最后一个已启用的 profile（会读不到卡）。

---

## 5. 验证

- 服务端 WebUI 概览页：**Agent 在线**、显示电池/信号/当前卡、短信条数正常；
- 锁屏 1 分钟后再看：仍在线（FGS + WakeLock + WifiLock 生效）；
- 概览页「手机端 · 无线调试与远程升级」卡片：
  - 授权状态显示 ✅（若 ⚠️ 回第 3 步）
  - 端口显示 `ip:port`（App 通过 mDNS 自动发现并上报，**不用手抄**）
  - 若显示 `旧版 APK` → 先按第 1 步升级

---

## 端口发现机制（为什么端口变了也能自动跟上）

- App 用 Android `NsdManager` 浏览 mDNS-SD 服务 **`_adb-tls-connect._tcp`** 拿到当前端口（`getprop` 读不到，SELinux 禁止）；
- 拿到的每个候选端口都会在手机侧做一次 **TCP 连通性校验**，校验失败（adbd 已换端口的陈旧 mDNS 记录）直接丢弃并继续重试；
- 每次**开关无线调试**后会重新发现+校验；服务端每次查询 `get_adb_wifi` 也会先对缓存端口做 TCP 探测，失效就重新发现（`freshSnapshot`）——**缓存端口永远是验证过的**；
- 手机端缓存的端口只在使用前探测通过时才复用，30 秒状态推送里的端口可能略旧，但真正执行 `adb connect`/`install` 的命令前都会走校验过的 `get_adb_wifi`；
- 端口每次 adbd 重启都是随机的（实测 40171 → 35999 → 34887 → 46055），所以任何地方都不会长期信任缓存端口。

## 6. 按需无线调试窗口（安全模式，推荐）

**默认无线调试是关的**，没有 adb 端口暴露。需要用 ADB 时（例如升级 APK）：

| 操作 | 结果 |
| --- | --- |
| WebUI 概览页点 **「开启 5 分钟」** | 手机临时写 `adb_wifi_enabled=1`，端口自动上报，倒计时结束自动关 |
| WebUI 点 **「一键安装到手机」** | 服务端自动：开 5 分钟窗口 → 等端口上报 → `adb connect` → `adb install -r` → **`finally` 里一定关掉**（失败/超时也关） |
| **「立即关闭」** | 立刻写回 0，端口消失 |

- 手机端有本地定时器兜底：即使服务端失联，窗口到期也会自己关；
- 服务重启后会读取已保存的窗口过期时间，过期就关掉；没有有效窗口时检测到无线调试开着会自动关掉（保证默认关闭）；
- 需要服务端启用远程安装（默认关闭）：运行环境变量
  - `GATEWAY_ALLOW_ADB_UPDATE=1`
  - `GATEWAY_ADB_PATH=<adb.exe 路径>`（默认从 PATH 找 `adb`）
  - `GATEWAY_AGENT_APK=<apk 路径>`（Windows 原生部署默认读 `%LOCALAPPDATA%\android-sim-gateway\app\agent.apk`，由部署脚本自动拷贝）

> **安全边界**：能连上无线调试的只有**持有你这台电脑 adb 私钥（`%USERPROFILE%\.android\adbkey`）的机器**；
> 局域网陌生设备拿不到配对码/私钥连不上。恶意 App 也无法读取 adb 端口或使用 adb（无 `MANAGE_DEBUGGING`）。
> `WRITE_SECURE_SETTINGS` 只发给 `com.eligw.simgateway` 这一个包；别人签同名包必须卸载重装，一卸载授权就没了。

---

## 7. 常见错误对照表

| 报错 / 现象 | 原因 | 处理 |
| --- | --- | --- |
| `SecurityException: ... GRANT_RUNTIME_PERMISSIONS`（`pm grant` 时） | 「USB 调试（安全设置）」没开 | 临时打开，再 `pm grant` |
| `Permission denial, must have ... WRITE_SECURE_SETTINGS`（`settings put` 时） | 同上 | 同上（或由 App 里改） |
| `INSTALL_FAILED_USER_RESTRICTED` | 没开「USB 安装」 | 开发者选项打开 |
| `cannot connect ... actively refused` | 端口上没有 adbd（无线调试被系统关了 / 端口已轮换） | 重新开无线调试，或直接用 App 上报的新端口 |
| `failed to connect ...` 超时 | 端口过时 / 手机和电脑不在同网段 | 用 App 上报的端口；确认同网段、没开 AP 隔离 |
| `adb pair` 报错 `Failed: Unable to start pairing client` | 配对码过期（约 1–2 分钟）或配对端口填错 | 重新点「使用配对码配对设备」，注意配对端口≠连接端口 |
| Wi-Fi 一断无线调试就没了 | **系统行为**：`AdbDebuggingManager` 断连时会把 `adb_wifi_enabled` 写回 0 | 用「按需窗口」模式；窗口期内重连 App 会自动恢复；窗口外默认关 |
| App 锁屏后掉线 | 省电策略杀后台 | 电池策略「无限制」+ 自启动 + 允许忽略电池优化 |
| 安全中心扫描后 adb 失效 | 开发者选项被自动关闭 | 重新打开；把开发者选项/本 App 加白名单 |
| 读卡失败 / 看不到 profile | ARA-M 未写或写在非空位 | 用全 0 空位重写 SHA-1；确认没禁用卡槽 |
| 服务端看到「旧版 APK」 | 手机装的是旧包 | 浏览器打开 `/api/v1/agent/apk` 下载安装 |

---

## 8. 新手机 Checklist

- [ ] 装 APK（浏览器下载或 `adb install -r`）
- [ ] 开发者选项：USB 调试 + **USB 调试（安全设置）** + USB 安装 + 无线调试
- [ ] 无线调试配对 → `adb connect` → `pm grant ... WRITE_SECURE_SETTINGS` → 校验 `granted=true`
- [ ] 关掉「USB 调试（安全设置）」（可选，权限不会丢）
- [ ] App 内：复制 SHA-1 → ESTKme ARA-M 写入全 0 空位
- [ ] App 内：授予权限 / 电池白名单 / 澎湃后台无限制 + 自启动 / OMAPI 读卡测试
- [ ] App 内：填 WS 地址 + Token → 保存并重连 → 启用后台服务
- [ ] WebUI 确认 Agent 在线、短信、eSIM 列表正常
- [ ] 锁屏 1 分钟后仍在线
- [ ] WebUI 概览页「无线调试」卡片显示授权 ✅、端口正常
- [ ] （可选）服务端设 `GATEWAY_ALLOW_ADB_UPDATE=1` 测试「一键安装到手机」，确认窗口自动关闭

---

## 附：服务端相关环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `GATEWAY_ADB_PATH` | `adb`（按 PATH 解析） | adb 可执行文件路径；空值 = 禁用远程安装 |
| `GATEWAY_AGENT_APK` | `<server目录>/agent.apk` | 供 `/api/v1/agent/apk` 下载/安装的 APK |
| `GATEWAY_ALLOW_ADB_UPDATE` | `0` | 设为 `1` 才允许 `POST /api/v1/agent/update` |
| `GATEWAY_ADB_UPDATE_TIMEOUT` | `180` | 远程安装整体超时（30–600 秒） |
