# AULA Neos75 Screen

[![License: GPL-3.0](https://img.shields.io/badge/License-GPL--3.0--only-blue.svg)](LICENSE)
[![Release](https://img.shields.io/github/v/release/Tsukumi233/aula-neos75-screen?label=Release)](https://github.com/Tsukumi233/aula-neos75-screen/releases/latest)
[![Platform: Windows / macOS](https://img.shields.io/badge/Platform-Windows%20%7C%20macOS-0078D6.svg)](#平台支持)
[![Website](https://img.shields.io/badge/Website-keyboard.hotaron.top-2c96ff.svg)](https://keyboard.hotaron.top/)
[![China Mirror](https://img.shields.io/badge/%E5%9B%BD%E5%86%85%E5%8A%A0%E9%80%9F-maozi.io-169c46.svg)](https://neos75screen-10l3j49z.maozi.io/)

**中文** | [English](README.en.md)

开源的 **狼蛛 AULA Neos75** 机械键盘桌面控制软件（**Aula Hub** 开源替代，支持 Windows 与 macOS）：480×360 实时自定义屏幕页面，与 1:1 实物 VIA / Vial 键盘控制。

[![狼蛛 AULA Neos75 开源桌面控制软件与 480×360 实时自定义屏幕预览](docs/assets/social-preview.jpg)](https://keyboard.hotaron.top/)

- **实时自定义屏幕**：内置时钟、系统监控、24 段音频频谱、磁带、辉光管与图片/动图/视频，挂入屏幕旋钮 **Page 7–14**，纯 RAM 运行不损耗闪存。
- **完整键盘功能支持**：1:1 实物 VIA / Vial 改键、双旋钮（键盘端 + 电脑端手势）、16 组宏、4 组高级键、44 种 RGB 灯效、自动备份与四款实机配色主题。
- **有线休眠**：原厂休眠只在无线时执行；开启「有线休眠由桌面端执行」后，有线下桌面端按「休眠时间」关闭键盘灯和小屏（只看键盘本身操作），按键 / 旋钮唤醒。有线暂不支持感应唤醒。
- **面向 AI 扩展**：内置本地接口、Skill 提示词与 `neos75ctl --json` CLI，一句话即可让 Claude Code / Codex / Cursor 编写并热重载自定义小屏页。

---

## 快速开始

无需安装 Python 或 Node.js，下载安装包即可使用。

### 1. 下载安装

- **官网主站**：https://keyboard.hotaron.top/
- **国内加速官网**：https://neos75screen-10l3j49z.maozi.io/
- **网盘 / 源码发布**：[**百度网盘**](https://pan.baidu.com/s/1ki_WR2AyOboMhMaExLJwYQ?pwd=vc84)（提取码 `vc84`） · [**GitHub Releases**](https://github.com/Tsukumi233/aula-neos75-screen/releases/latest)

安装包说明：

- **Windows 10 / 11（x64 / ARM64）**：运行对应架构的 `Neos75Screen-Setup-<版本>-{x64,arm64}.exe`（当前用户安装，无需管理员权限；首次遇 SmartScreen 点「更多信息 → 仍要运行」）。
- **macOS（Apple Silicon arm64 / Intel x64）**：打开对应架构的 `Neos75Screen-<版本>-{arm64,x64}.dmg` 拖入「应用程序」。首次打开若提示无法验证，终端执行一次：
  ```bash
  xattr -cr /Applications/Neos75Screen.app
  ```

> **自动更新**：默认优先直连 GitHub，受阻时自动回退国内镜像 `keyboard.hotaron.top`；可在「应用设置 → 更新与关于」切换更新源或测试版通道。
>
> 首次升级到支持组件更新的版本要安装一次完整应用。此后遇到兼容版本，点「一键更新并重启」即可保留安装目录和自定义页面。支持文件增量的版本优先下载有变化的文件，旧版仍按组件更新。macOS 尽量沿用原有授权，首次迁移、更换原生助手或升级 Electron 时仍可能需要重新授权。详见[组件更新与回滚](docs/MODULE_UPDATES.md)。

### 2. 插线即用（无需改固件）

使用 **USB 或 2.4G 接收器**连接键盘（蓝牙不支持 VIA），即可直接改键、调灯、录制宏和配置双旋钮。首次连接会自动保存 `keyboard_backup.json` 备份，随时可一键恢复。

### 3. 解锁实时自定义屏幕（可选）

若只需使用改键、旋钮与调灯功能可跳过此步。如需在屏幕上显示自定义实时页面：

1. 用 **USB 数据线直连**键盘并退出 Aula Hub；
2. 打开桌面端 **「屏幕固件」**，首次刷入点 **「立即启用」**，已刷 V5 时点 **「立即升级」**。

> **Windows 首次升级**　如果屏幕升级接口缺少驱动，应用会请求管理员授权，使用系统自带的 WinUSB。无需手动选择 USB 设备。
>
> **电脑找不到屏幕？** 退出 Aula Hub，用 USB 数据线直连一把键盘，在「屏幕固件」点 **「一键救砖」**。屏幕能正常启动就不会刷写。详见[恢复屏幕驱动](docs/SCREEN_DRIVER.md)。

**V6 支持[双通道 HID 加速](docs/USB_HID.md)**。「应用设置 → 高级 → 画面传输模式」默认为自动。macOS 默认串行，Windows 在兼容的固件上优先并发，并发失败后会记住该固件构建，重连或重启后优先串行。如果仍断连，可手动选择「串行双通道」或「常规 HID」。已装 V6 只需更新桌面软件，无需重刷。

「屏幕固件」会分别列出官方固件和实时补丁。点 **「检查更新」** 会按当前应用支持的版本核对设备，写入前可再次确认目标。升级后若白屏或反复断开，先点 **「验证显示」**，无需重刷。展开 **「更新与诊断记录」** 可筛选异常、复制摘要或导出完整诊断记录。

展开 **「高级选项」→「指定补丁版本」** 可手动强制刷入与当前底包匹配的 V3、V4、V5 或 V6，支持同版重刷。详见[验证和排障](docs/USB_HID.md#在客户端验证和排障)。

需要回到未打补丁的状态时，可在 **「高级选项」→「救砖方式」** 选择「恢复官方基准」。9 月出厂版和公开版使用狼蛛云端公开版，11 月内测版使用与屏幕资源匹配的内测原版。通过启动核验后再决定是否重新打补丁。详见[恢复条件](docs/USB_HID.md#恢复官方基准)。

安装包内置离线补丁，刷写前会自动完成全量只读备份、核对官方构建签名并仅写入 App 区（不动引导区与配置页）。日常实时画面只在 RAM 运行，原厂 Page 1–6 完整保留；可在「救砖方式」选择「恢复原厂」（无本机备份亦可从闪存校验剥离还原）。

<details>
<summary>命令行一键刷入 / 还原（Windows PowerShell，可选）</summary>

需要 Python 3.10+：

```powershell
# 刷入实时屏幕固件
irm https://raw.githubusercontent.com/Tsukumi233/aula-neos75-screen/main/tools/bootstrap_patch.ps1 | iex

# 还原原厂固件
& ([scriptblock]::Create((irm https://raw.githubusercontent.com/Tsukumi233/aula-neos75-screen/main/tools/bootstrap_patch.ps1))) --restore
```

已克隆仓库时也可直接运行 `powershell -ExecutionPolicy Bypass -File tools/patch_screen.ps1`（加 `--restore` 还原）。

</details>

### 4. 编排页面与 AI 生成

- 在 **「屏幕页面」** 拖动排序，或直接把图片、动图、视频与 480×360 HTML 拖进窗口，1 秒内热更新上屏（也支持将动图/视频持久化写入原厂离线 **Page 5**）。
- 在「屏幕页面」的页面库点击 **「复制 AI 提示词」**，粘贴给能读取本机文件并执行命令的 AI 工具，再说想显示什么或调整哪些设置。
- 可以单独发布页面、数据源，也可以一起做成[页面插件](docs/PAGE_PLUGINS.md)。在侧栏「插件」列表底部展开「示例插件」，即可试用[磁盘空间示例](examples/storage/plugin.json)，两张页面共用一个程序。授权后，应用会自动启动和停止托管服务，无需打开终端或手动配对。随应用安装的插件也可以[整包复制到兼容的应用中](docs/PAGE_PLUGINS.md)。
- **显示 AI 订阅额度**时，可以直接说「把我的 Codex 订阅用量放到键盘小屏上」。智能体会按 [Skill 接入指南](.claude/skills/neos75-screen/references/agent-usage.md) 查询用量，复用或添加内置「任务与额度」页，无需自己写 HTML。可用数据和自动更新方式取决于所用工具。

---

## 内置页面

原厂 6 页之后，屏幕旋钮默认按下表顺序切换。已保存的页面和顺序会保留。

只想在已选页面之间循环，可在「屏幕页面 → 旋钮循环」开启 **跳过原厂页**。开启后，小屏、桌面应用和 `neos75ctl pages` 都从 Page 1 开始编号，关闭后恢复从 Page 7 开始编号。首尾可双向循环，只选一页时停留在该页。该选项需要屏幕固件支持旋钮接管，停止实时显示或断开电脑后恢复原厂循环，不影响离线 Page 5。

| 页码 | 页面 | 默认效果 |
|---|---|---|
| Page 7 | 磁带 `neos_cassette` | 色带和带轴随专辑封面变色 |
| Page 8 | Hi-Fi 播放器 `neos_hifi_player` | 专辑封面与 24 段实时音频频谱 |
| Page 9 | 正在播放 `neos_player` | 播放时半露的黑胶旋转，保留键盘状态栏 |
| Page 10 | 沉浸封面 `neos_cover` | 默认封面流展示当前与近期专辑封面，背景跟随封面配色 |
| Page 11 | Hi-Fi 电平表 `neos_hifi_meters` | CPU / GPU 指针 VU 表与四路系统推子 |

音乐页优先显示系统封面，找到更清晰的版本后自动替换。网易云音乐在 macOS 上匹配本机图片缓存，在 Windows 上从播放器日志读取专辑图片地址，通过 HTTPS 向网易云请求封面。匹配失败或离线时保留系统封面。

页面库还提供 Hi-Fi 表盘（`neos_hifi_clock`）、数码管时钟（`neos_nixie`）、时钟（`neos_clock`）、系统监控（`neos_system`）和本地图片、动图与视频播放（`neos_media`）。

社区用户 **coolmanman** 提供的 **Pip-Boy 3000**（`neos_pipboy`）在「系统与键盘」分类下。用「屏幕上一项 / 下一项」切换系统监控、时钟和音乐波形，按「屏幕确认」切换荧光绿、琥珀黄和冰蓝。也可以在页面设置中用本地动图替换小人。

「网络收音机」可搜索、导入和收藏电台，自选切页后是否继续播放。「画中画投屏」需手动开始，仅在该页显示时采集所选来源，切回后恢复，重启后需重新授权。

也可以选用[专注计时、立体声电平、世界时钟和状态灯牌](design/neos/README.md)，或把「沉浸封面」切换为「大封套」与「黑胶唱盘」。这些选项不会改变默认轮播。

渲染器仅发送发生变化的 16×16 区域块并配合 RAM 页缓存：小区域动效约 **47 FPS**，24 段频谱约 **13–17 FPS**，切页约 **5 ms**。

---

## 快捷指令

在 **屏幕页面 → 快捷指令** 点「新建指令」，或从「指令精选」选一个例子。选好触发条件，按顺序添加操作，在右侧保存。总开关默认关闭，使用时请确认总开关和指令开关都已开启。

- **专注计时** 开始时同步「专注中」状态，显示顶部提醒，等待 5 秒后切到专注计时页。结束后恢复原页。
- **屏保与息屏** 是一条可编辑、可停用、不能删除的内置指令。你也可以自己创建一条，选「电脑状态 → 无操作」，设为 300 秒，打开「播放媒体时暂缓」，依次添加「显示屏保 → 等待 600 秒 → 关闭背光」。这样空闲 5 分钟开始屏保，第 15 分钟息屏。
- **应用切换** 可用「插件」里的「前台应用」示例。授权后，在同一条指令里切页并同步状态。[查看插件示例](docs/PAGE_PLUGINS.md#快捷指令)。

拖动左侧手柄或聚焦手柄后按上下方向键，可以调整指令优先级和操作顺序。没有等待间隔的操作同时生效。临时显示不占旋钮位置，转动旋钮可取回控制权。通知由插件或本机程序主动推送，应用不会读取系统通知中心。

「显示屏保」可选页面库或旋钮循环里的页面，也可在抽屉中预览鱼缸、字符雨并调整配色。锁定期间只允许本地鱼缸、字符雨或黑屏。选择「锁定或显示器熄灭」时，从最先发生的事件开始计时，亮屏并解锁后恢复。自动息屏结束后恢复原亮度，手动关闭的背光保持关闭。

适用于 Windows 和 macOS 上由桌面应用驱动的实时页。系统报告显示器熄灭时才会触发，单独按显示器电源键可能没有系统事件。原厂页、电脑睡眠和 USB 断开期间由固件控制。固件不支持实时背光时，息屏只显示黑色画面。

## 平台支持

| 功能 | Windows 10 / 11（x64 / ARM64） | macOS（Apple Silicon / Intel） |
|---|---|---|
| 键盘改键 / 宏 / 高级键 / RGB（有线 & 2.4G） | ✅ | ✅ |
| 480×360 实时屏幕与自定义 HTML | ✅ 内置渲染 | ✅ 内置渲染 |
| 系统监控 | ✅ CPU / GPU / 内存 / 温度 / 磁盘 / 网速 | ✅ CPU / GPU / 内存 / 磁盘 / 网速 / 热状态 |
| 曲目与 24 段音频频谱 | ✅ WASAPI 环回 | ✅ 可选「系统媒体信息」读取全部播放器，默认 Apple Music / Spotify；14.2+ Core Audio Tap |
| 双旋钮电脑端手势 | ✅ | ✅ 支持可还原 VIA 增强模式 |
| 有线休眠（桌面端执行） | ✅ | ✅ 需输入监控权限感知键盘活动 |
| 一键刷写与无损还原屏幕固件 | ✅ 系统自带的 WinUSB 和 HID | ✅ 原生 USB DFU（免驱） |

> macOS 上实时屏幕、VIA 改键和 USB DFU 均免系统隐私授权；音频频谱、曲目读取与本机旋钮可在「应用设置 → macOS 系统权限」中查看状态。
> 曲目默认读取 Apple Music / Spotify（自动化授权）；同页的「系统媒体信息」是可选开关，一键启用后读取所有播放器的曲目与进度，可随时卸载，未启用时保持默认回退。

---

## 固件安全与支持版本

> [!WARNING]
> **本仓库不包含也不分发任何厂商原厂固件二进制或官方 UI 素材。** 刷写存在硬件风险，请保留自动生成的原厂备份。

- **白名单协议守卫**：所有屏幕 HID 指令必经 [`guard.py`](sdk/src/neos75screen/guard.py)，所有键盘 VIA/Vial 指令必经 [`via.py`](sdk/src/neos75screen/via.py) 的 `SafeApi`，拦截擦除、重启与未授权写入。
- **未知固件自动拒绝**：刷写前核对官方构建签名，未适配版本会在只读备份后安全中止；遇新版本欢迎提交 [固件适配 Issue](.github/ISSUE_TEMPLATE/firmware_support.md)。

<details>
<summary>已适配的原厂屏幕固件构建与技术文档</summary>

| 来源 | 原厂构建串 | App 区 SHA-256（`0x8000..0x7EFFF`） | 状态 |
|---|---|---|---|
| 出厂预装版 | `V1.0.3 Sep  6 2026 23:18:16` | `66679ff2cb06ab5a5e47673f679e14e68bf2082fb6401b3808ca58d7f2e1a40c` | ✅ 真机验收 |
| Aula Hub 云端版（ID 420） | `V1.0.3 Sep  6 2026 20:47:09` | `74f2fa47a76206526ade19dc66c398fa18dbfecf779c008b4470cf63706a726b` | ✅ 模拟器校验 |
| 2026-11 内测版 | `V1.0.3 Nov 11 2026 00:21:02` | `04f51db018753ea54293b880d8f15790afa4c504e2d5b1bc9e4fc29c2f014cc8`（或工具箱刷写 `c9ee32bb…`） | ✅ 真机验收 |

技术文档：[`firmware/README.md`](firmware/README.md) · [`docs/PROTOCOL.md`](docs/PROTOCOL.md) · [`docs/DESIGN.md`](docs/DESIGN.md) · [`docs/FIRMWARE.md`](docs/FIRMWARE.md) · [`sdk/README.md`](sdk/README.md) · [`API.md`](sdk/src/neos75screen/service/API.md) · [`SKILL.md`](.claude/skills/neos75-screen/SKILL.md)

</details>

---

## 常见问题（FAQ）

<details>
<summary>支持 Windows 和 macOS 吗？需要安装原厂 Aula Hub 吗？</summary>

完整支持 Windows 10 / 11（x64 / ARM64）与 macOS（Apple Silicon / Intel），可独立替代原厂 Aula Hub 完成改键、双旋钮、宏、高级键、RGB 灯效与 480×360 实时屏幕控制；仅在刷写屏幕固件前需先退出 Aula Hub 以避免占用设备。

</details>

<details>
<summary>自定义实时屏幕安全吗？会影响原厂页面或损耗闪存吗？</summary>

日常实时画面仅在屏幕 MCU 的 RAM 中运行，不会反复写入闪存，原厂 Page 1–6 完整保留；刷写前会自动完成全量只读备份与官方构建签名校验，随时可在「屏幕固件 → 高级选项 → 救砖方式」选择恢复原厂固件。

</details>

<details>
<summary>有线、2.4G 无线和蓝牙模式分别支持哪些功能？</summary>

USB 有线与 2.4G 接收器均支持 VIA / Vial 改键、宏、双旋钮和 RGB 灯效配置（蓝牙模式不暴露 VIA 接口）；480×360 实时屏幕推送与固件刷写需通过 USB 数据线直连。

</details>

<details>
<summary>如何为狼蛛 Neos75 小屏制作自定义页面（歌词、监控、动图/视频）？</summary>

在桌面端「屏幕页面」可直接拖入图片、GIF、WebP、视频或任意 480×360 HTML 页面实时上屏。也可以在页面库点击「复制 AI 提示词」，交给 Claude Code、Codex 或 Cursor 生成并热重载专属页面。

</details>

---

## 开发者：从源码运行与打包

**Windows（Python 3.10+ & Node.js LTS）**

```powershell
powershell -ExecutionPolicy Bypass -File setup.ps1   # 初始化环境与本地资源
.\Neos75.cmd                                         # 启动桌面端（真机）
npm --prefix app run fake                            # 无键盘模拟模式
sdk\.venv\Scripts\python tools\ci_check.py           # 本地测试与检查
sdk\.venv\Scripts\python tools\build_app.py          # 构建 Windows 安装包
```

**macOS（Apple Silicon，需 Xcode 命令行工具，打包需 uv）**

```bash
./setup.sh --skip-device                             # 初始化 SDK、Helper 与桌面端
npm --prefix app start                               # 启动桌面端（真机）
npm --prefix app run fake                            # 无键盘模拟模式
sdk/.venv/bin/python tools/ci_check.py               # 本地测试与检查
sdk/.venv/bin/python tools/build_app.py --prebuilt-dir /path/to/prebuilt
```

<details>
<summary>仓库目录结构</summary>

| 目录 | 说明 |
|---|---|
| `app/` | Electron 桌面应用与打包配置 |
| `sdk/` | Python SDK、本地服务 `neos75d`、CLI `neos75ctl` 与离屏渲染器 |
| `design/` | 内置页面（`neos/`、`widgets/`）与用户自定义页面（`custom/`） |
| `firmware/` | 屏幕补丁生成器、Thumb-2 C 运行时与 Unicorn 模拟器测试 |
| `tools/` | 刷机工具、打包脚本、本地 CI 与官网/国内镜像 Worker（`cf-mirror/`） |
| `hwtest/` | 真机验收与回归脚本 |
| `docs/` | 协议、架构与硬件验收文档 |

</details>

---

## 致谢与灵感来源

- **设计师 MSH**：致谢 AULA Neos75 官方原版屏幕视觉设计（`neos_clock`、`neos_system`、`neos_player`、`neos_hifi_clock`、`neos_hifi_meters`、`neos_hifi_player`、`neos_nixie`、`neos_media`、`neos_photo` 等页面均在官方原版视觉素材之上延展绘制）。
- **社区用户 coolmanman**：致谢扩展功能页（专注计时、立体声电平、世界时钟、状态灯牌、双向网速、任务与额度、逐时天气、日程、会议状态、键位速查、随歌、打字节奏、赛博鱼缸、字符雨）与「沉浸封面」封面流样式的创意灵感。
- **开源作品原作者（MIT）**：[Tom Hazledine](https://codepen.io/tomhazledine/pen/RwxeVw)（CSS Cassette · 磁带）、[Paul Noble](https://codepen.io/paulnoble/pen/gbPGMZZ)（CSS Clock · Hi-Fi 表盘）、[J Lopes](https://codepen.io/offeringofpie/pen/ogveLjq)（Skeuomorphic boombox · Hi-Fi 电平表）、[K Rajtilak](https://github.com/rajtilak-2020/nixie-tube-clock)（nixie-tube-clock · 辉光管 / 数码管）、[Jordan Eldredge 等](https://github.com/captbaritone/webamp)（Webamp）。完整第三方素材与字体许可登记在 [`design/SOURCES.md`](design/SOURCES.md)。

---

## 许可证与声明

- 贡献指南：[`CONTRIBUTING.md`](CONTRIBUTING.md) · 安全说明：[`SECURITY.md`](SECURITY.md) · 更新日志：[`CHANGELOG.md`](CHANGELOG.md)
- 本项目为独立社区开源项目，与 **AULA（狼蛛）** 无隶属或官方背书关系。
- 源代码遵循 **[GNU General Public License v3.0 (GPL-3.0-only)](LICENSE)**；第三方依赖与素材出处见 [`design/SOURCES.md`](design/SOURCES.md) 与 [`sdk/pyproject.toml`](sdk/pyproject.toml)。
