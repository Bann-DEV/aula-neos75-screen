# Neos75 屏幕（桌面端）

AULA Neos75 的开源桌面程序，代替 Aula Hub：键盘本身（按键、旋钮、宏、高级键、灯光、性能）和
我们做的屏幕实时页面（Page 7–14）并列在左侧导航里，外加开机启动和托盘。界面沿用原厂 Néos 风格：黑底、
发丝线胶囊、MiSans 细体，品牌标识和原厂页面缩略图按需取自本机解包的官方 UI 包（`design/official`，用
`python tools/ui_pack.py` 获取，不进 git；没有时自动用文字代替）。

> <!-- TODO: 将截图拖拽到 GitHub 编辑器生成图片链接后，替换此处占位说明 -->
> **界面截图占位**：待上传截图后替换链接（本地可运行 `npm run shots` 在模拟模式下生成完整截图到 `screenshots/`）。

## 启动

需要：`sdk/.venv`（Python SDK）、系统 Chrome 或 Edge、Node.js。第一次：

```bash
cd app
npm install
```

```bash
npm start          # 平时用这个：连接真实键盘屏幕（没插键盘时显示“未找到键盘屏幕”，插上后自动连上）
```

```bash
npm run fake       # 仅演示/开发：模拟设备，不需要键盘
```

模拟模式下标题栏和屏幕画面上一直有黄色的“模拟数据 · 未连接键盘”标记，状态栏不显示电量，命令行
`status` 也会标明；模拟设备默认不上报任何电量。如果发现已经在运行的服务模式不对（例如留下的模拟服务），
`npm start` 会先关掉它，再用真实键盘启动。

程序启动时先找已在运行的屏幕服务（`%APPDATA%\neos75screen\service.json`），没有就自己启动
`sdk/.venv/Scripts/python -m neos75screen.service`（安装版用自带的 `resources/python`），退出时关掉自己启动的服务。服务日志：
`%APPDATA%\neos75screen\neos75d.log`。

左侧导航分为键盘、屏幕和管理三组。

**键盘**（代替 Aula Hub；写进键盘存储，换电脑、不开本应用也有效；有线和 2.4G 接收器都能用，蓝牙不行）

- **按键映射**下方列出各层的当前绑定。搜索「静音」或「Fn + Z」，将鼠标移到结果上可在键盘图中定位。
  - 向下滚动时，分类和搜索栏会留在顶部。点「收起键盘」可以查看更多行，换键时键盘会临时展开，完成或取消后回到原来的位置。
  - 点击键盘上的键或列表中的功能，可查看该位置在其他层的绑定、搜索新功能或「录入快捷键」。核对后点「写入键盘」。
  - 点击「换键」，在键盘图上选择同层的另一个键，核对两个键的变化后点「确认互换并写入」。按 Esc 可取消。
  - 点击右上角「说明书」可在默认浏览器中打开狼蛛官方 PDF。
- **旋钮**按屏幕旋钮和音量旋钮分列，分别列出顺时针、逆时针、按下、按住顺时针和按住逆时针五个动作。每个动作要么
  **写进键盘**（按层，任何电脑都有效，只能选键码），要么交给**电脑端**（打开程序/文件/网址、任意组合键、
  屏幕翻页、滚动、缩放……，需本应用在运行，存在 `%APPDATA%\neos75screen\knobs.json`）。“按住转动”只能
  由电脑端处理。键盘按键需点「写入键盘」确认，电脑端动作自动保存。关闭顶部开关后旋钮按键盘里的设置工作。
  - 屏幕旋钮转动交给电脑端时，靠屏幕固件的“旋钮接管”（flags 127），屏幕要在显示；只设置了“按住转动”时，
    平时转动照常翻页。
  - 按下、音量旋钮由电脑端键盘钩子接管（只认 Neos75 键盘：有线和 2.4G 接收器都验证过）。
- **宏录制**支持 16 个宏，共 1187 字节。可以逐步添加按键、延时和文字，也可以在键盘上录制，可选录下停顿。
  改完点「写入键盘」，16 个宏一起写入。到「按键映射」把某个键设成「宏 n」使用。
  宏名只存在本机（`keyboard_names.json`）。
- **高级键**：4 个，即 Vial 的 tap dance：点按、按住、双击、点按后按住各发一个键，判定时间可调。官方驱动
  的“按住/单击（MT）”就是“点按 + 按住”；它的“切换开关（TGL）”这块键盘的固件不支持（读取返回错误）。
- **灯光效果**分为基础、动态和按键互动，选中后可调整该灯效支持的参数。
- **性能设置**包括 Windows/macOS、按键响应间隔、防抖方式、休眠时间、感应唤醒、电脑灯光同步（官方驱动的
  “性能设置”就是这六项）。休眠与感应唤醒原厂只在无线时由键盘固件执行；开启「有线休眠由桌面端执行」后，
  应用运行时会按同样的休眠时间关闭键盘灯，支持实时背光的自定义页面也会息屏。
  按键或操作旋钮即可唤醒，有线暂不支持感应唤醒。macOS 需授予输入监控权限。

**屏幕**

- 在**屏幕页面**左侧查看实时画面，在预览下方切换样式。「运行详情」里可以查看帧率或重启显示。停止显示会释放 USB 设备。
- 右侧的**旋钮循环**支持拖动或用上移、下移按钮排序。点开一行可调整选项或移除页面。
- 在**页面库**搜索页面，点缩略图预览设置，或点「添加」直接加入循环。可以把本地文件拖入页面库或旋钮循环。

**管理**

- **设备与备份**：键盘和屏幕的连接、电量、协议、固件构建、宏与高级键的容量。第一次读取键盘时自动备份
  按键、旋钮、灯光、性能、宏和高级键（`%APPDATA%\neos75screen\keyboard_backup.json`），可一键恢复。
- **应用设置**按外观与通用、系统权限（仅 macOS）、软件更新和高级分组。刷新间隔、画质和额外页面文件夹在「高级」中。
- **常见问题**和**运行日志**可用于排查连接问题和复制诊断信息。

连接键盘后，标题栏右侧显示连接方式和电量。

不做的事：恢复出厂、固件升级、Vial 解锁——它们会擦除或重刷键盘；本应用不会写入会重启或擦除键盘/屏幕的
键码（QMK 的 bootloader/EEPROM 清除、厂商的“屏幕复位/出厂/刷写”），只调用白名单里的操作
（`sdk/src/neos75screen/via.py`）。

实现：VIA 协议用开源库 [qmk-via-api](https://github.com/srwi/qmk-via-api)（GPL-3.0，VIA 官方应用键盘接口的
移植），我们只包了一层守卫和这把键盘特有的部分（系统设置、电量、Vial tap dance）。键盘布局来自 Aula Hub
自带的官方 VIA 定义 `design/official/AULA-Neos75_via_v3.json`（不进 git，打包时带上），用
[pykle-serial](https://pypi.org/project/pykle-serial/)（MIT）解析；没有这个文件时按 7×15 矩阵显示。键盘
主控是厂商改的 QMK，同时支持 VIA 12 和 Vial 6。Aula Hub 每次改键后会发 `15 01 00…`，在这个固件里就是
“写编码器”，会把 Fn+音量旋钮逆时针清空；本应用不发。

## 安装包

```bash
sdk\.venv\Scripts\python tools\build_app.py
```

在仓库根目录运行，生成 `app/dist/Neos75Screen-Setup-<版本>.exe`（约 140 MB；`dist/`
不进 git，且包含本机解包的官方底图素材）。脚本做这些事：

- 下载和 `sdk/.venv` 同版本的官方 Python 嵌入版，把 SDK 和小组件依赖（psutil、媒体信息；音频频谱直接用标准库 WASAPI + 纯 Python FFT，不再打包 numpy/OpenBLAS）
  装进去，放在 `resources/python`；
- 复制页面、素材与智能体技能到 `resources/design`、`resources/skill`，包括入口文档、参考资料和接入脚本。
- （Windows）预编译出厂版与云端版的纯开源实时补丁运行时到 `resources/flasher/prebuilt`（共约 12 KB，不含任何原厂固件代码）。首次升级按需请求管理员授权，使用系统自带的 WinUSB。屏幕驱动误装时可用「一键救砖」恢复 HID。
- 用 electron-builder 打成 NSIS 安装包。

为什么里面有 Python：窗口是 Electron，但和键盘通信（USB HID）、渲染页面、读取系统和媒体信息的屏幕服务
一直是 Python SDK（开发版用 `sdk/.venv`）。安装版自带一份，电脑上不用另装 Python。

安装版的行为：

- 装到 `%LOCALAPPDATA%\Programs\Neos75Screen`（可改目录），开始菜单和桌面快捷方式，「应用和功能」里可以
  卸载。设置、页面选择、日志与自定义 HTML 页面（`%APPDATA%\neos75screen\design\custom`）保存在数据目录，
  升级或卸载时均保留（从旧版升级时会自动无损迁移原安装目录里的自定义页面）。
- 页面用系统的 Chrome 渲染，没有 Chrome 就用 Edge（Windows 自带）。服务与 `neos75ctl check` 直接用 DevTools
  协议控制这个后台浏览器（`sdk/src/neos75screen/live/cdp.py`，连接用 websocket-client），无需 Playwright，
  安装版也可完整运行离线页面自检。
- 内存：旋钮循环里的页面同在一个渲染进程（`--process-per-site`）；页面库预览用的浏览器空闲 1 分钟就关掉，
  需要时再开；关掉窗口（到托盘）会真的关闭它，托盘里再打开时重新建。
- 覆盖安装或卸载前，安装程序先让正在运行的应用正常退出（`Neos75Screen.exe --quit`），屏幕服务随之停止。
  应用被强行结束时，服务也会自己退出（`NEOS75_PARENT_PID`），不会占着键盘和文件。
- 开发版（`Neos75.cmd`）和安装版不能同时开：两者共用同一个单实例锁和屏幕服务。开发版曾打开过开机启动时，
  安装版第一次启动会接管这一项，避免登录时启动两次。
- 安装包没有代码签名，第一次运行时 SmartScreen 可能提示「未知发布者」，点「更多信息 → 仍要运行」。

## 给智能体

同一个服务也给命令行和智能体用（界面和智能体可以同时操作，互相看到变化），CLI（`neos75ctl --json`）与 Skill
已覆盖屏幕页面、自定义 HTML 页面全流程（新建/编辑热重载/CDP 自检/预览/删除）、电脑端旋钮动作以及 VIA/Vial
键盘全部配置（改键、固件旋钮、灯光、系统性能、宏、高级键、标签与备份还原）。

在「屏幕页面」的页面库点击「复制 AI 提示词」。提示词使用当前运行软件的**真实路径**（安装版指向安装目录内的
`resources/skill/SKILL.md`、`reference.md`、`API.md` 与自带 Python，自定义页面目录指向数据目录中的
`design/custom`，开发版指向仓库内的 `.claude/skills/neos75-screen/SKILL.md` 与 `sdk/.venv`）。把它粘贴给能访问本机文件和命令行的智能体，再说明需求。

例如「把我的 AI 订阅用量显示在键盘上」。智能体会按 Skill 中的 [任务与额度接入指南](../.claude/skills/neos75-screen/references/agent-usage.md) 查找用量来源并配置内置页。接入时保持应用运行，页面库预览中的数字只作示例。

```bash
sdk/.venv/Scripts/neos75ctl status --json
```

HTTP API：`sdk/src/neos75screen/service/API.md`。

## 截图

```bash
npm run shots      # 用模拟设备打开界面，自动截图到 screenshots/ 后退出
```

截图前可设 `NEOS75_HOME` 指向一个临时文件夹，以免改动自己的页面选择。截图用的是模拟设备，所以图上带着“模拟数据”标记。

模拟模式下服务还会带一把模拟键盘（按真实键盘读出的出厂键位），所以键盘的各页也能截图。

| 文件 | 内容 |
|---|---|
| `screenshots/01-screen.png` | 屏幕页面：屏幕镜像（旋钮已转到 Page 8）、旋钮循环、页面库 |
| `screenshots/02-page-options.png` | “图片”页的选项与预览 |
| `screenshots/03-add-page.png` | 从页面库添加 Hi-Fi 播放器 |
| `screenshots/04-library.png` | 页面库 |
| `screenshots/05-keys.png` | 按键：键盘图和键码选择器 |
| `screenshots/06-knobs.png` | 旋钮：两个旋钮的动作和编辑器 |
| `screenshots/07-macros.png` | 宏编辑 |
| `screenshots/08-advanced.png` | 高级键 |
| `screenshots/09-lighting.png` | 灯光 |
| `screenshots/10-performance.png` | 性能 |
| `screenshots/11-device.png` | 设备与备份 |
| `screenshots/12-settings.png` | 应用设置 |
| `screenshots/16-bindings.png` | 当前功能与键位 |
| `screenshots/17-swap.png` | 互换键位预览 |
| `screenshots/18-find-mute.png` | 跨层查找静音 |
| `screenshots/19-bindings-list.png` | 收起键盘浏览绑定 |
| `screenshots/20-bindings-scroll.png` | 滚动时固定分类与搜索 |

## 文件

- `main.js`：主进程（找/启动服务、窗口、托盘、开机启动、文件选择、截图模式）
- `preload.js`：页面可用的少量接口（无 Node 权限）
- `renderer/`：界面（原生 HTML/CSS/JS），直接调用服务的 localhost API 和事件流；`keyboard.js` 是键盘各页，
  `app.js` 是导航、屏幕页面、设置和日志
- `assets/ring.png`：没有官方 UI 包时的托盘图标
- `installer.nsh`：安装程序的关闭应用步骤（先请应用退出，再结束安装目录里剩下的进程）
- `../tools/build_app.py`：生成安装包
