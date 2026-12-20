# V6 双通道 HID 显示与 USB 吞吐实验

在桌面端打开「屏幕固件」，首次使用点「立即启用」，已安装 V5 时可点「立即升级」。已装 V6 可完全退出旧客户端再启动新版，无需重刷。点「验证显示」可检查实际传输通道和前台画面。

**macOS 上的 V6 默认使用串行双通道 HID。** Windows 在 9 月出厂版（23:18:16）和 11 月内测版（00:21:02）上先尝试并发，9 月 Aula Hub 公开版（20:47:09）和无法确认构建的 V6 直接使用串行模式。

9 月公开版曾出现普通 V5 正常、升级 V6 后反复断开的情况。即使等待 85 秒，日志仍显示首帧第 1 或第 2 份 Feature 报告遇到 `WinError 31`，随后设备断开，原连接上的 BA 重发无法完成。

V6 的两个 OUT 端点共用接收缓冲区和状态寄存器。兼容模式从首帧起先完成高速 Feature 传输，再发一个中断 OUT 尾包，避免同时写入。页缓存和局部刷新也使用这个顺序。两种模式都要求电脑支持 2048 B Feature。

在同一份 9 月公开版镜像上用 Unicorn 仿真，先缓存再显示同一张 21,258 字节的全屏 JPEG，随后局部更新一次。V5 使用 730 个 BA 包。V6 搭配 1.11.1 使用 21 份 Feature 和 37 个尾包，兼容模式使用 23 份 Feature 和 3 个尾包。三次传输都收到带帧编号的完成事件，没有回退 BA。[故障注入测试](../tests/integration/test_dual_hid.py)表明，若 EP0 中断读到 EP2 的接收状态，固件会拒收该报告。仿真未复现屏幕重启，不能确定真机曾发生该冲突，9 月公开版兼容模式的真机帧率仍有待测量。

一键刷写会分别校验出厂版、9 月 Aula Hub 公开版和 11 月内测版。内测版带或不带 16 字节 DFU 后缀都支持，保留设备原有状态。四种镜像都经过编译、预编译重建、仿真和还原校验。下列 V6 真机数据均来自 11 月内测版。

### macOS 串行双通道实测

2026-12-17，Apple Silicon Mac 连接 11 月内测版 V6。同一张图使用 10 份 Feature 和 1 个尾包，串行写入成功，并发时第一份 Feature 触发 EP0 STALL，随后屏幕重新枚举。未确定固件内部触发条件。

按下文 Windows 测试相同的四组 JPEG，每组 60 帧。串行双通道的简单、中等和密集全屏分别为 21.61、17.44、9.00 fps，局部频谱为 38.60 fps。含预热共 241 帧，全部得到确认，无错误、溢出或单通道回退。

日常显示保留单个 HID 接口及原有 VID/PID，报告描述符增加 2048 B Feature。第二条通道不可用时自动通过原来的 BA 协议显示，无需重刷。Windows 刷写阶段的 DFU 驱动与日常显示无关。

## V6 一键升级与真机测试

2026-12-16 在 Windows x64 上通过桌面端「立即升级」将 `ZG06_2.31_V2.0` 从 V5 双通道实验版升级至 V6。原厂底包为 `V1.0.3 Nov 11 2026 00:21:02`，重建摘要前缀为 `c9ee32bb7ba8`。内置补丁生成 406,506 字节镜像，写入后全量回读与发布摘要 `078214ca8b6266c3…` 一致。设备重启返回协议 2、补丁 6、`flags=0xff`、`flags2=0x43f`，桌面端恢复显示。

用[对照工具](../hwtest/bench_dual_hid.py)在同一份 V6 上分别关闭和开启双通道。四组各用相同的 60 张预生成 JPEG，质量 85，BA 确认窗口为 3。计时从 SDK 提交图片到设备确认显示完成，包含传输、校验、解码和显示操作，不含页面渲染和编码。加预热共 481 帧，成功计数与帧序号连续，设备错误和溢出均为 0。

| 场景 | 平均 JPEG 字节 | 单通道 fps | 双通道 fps | 倍率 | 双通道 P95 耗时 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 480×360 简单背景 | 11,672 | 4.89 | 23.51 | 4.81× | 50.07 ms |
| 480×360 中等细节 | 14,911 | 3.87 | 20.68 | 5.34× | 58.00 ms |
| 480×360 密集细节 | 35,069 | 1.68 | 10.38 | 6.17× | 115.10 ms |
| 320×64 频谱区域 | 3,393 | 15.52 | 47.85 | 3.08× | 21.09 ms |

**首次持续压测发生一次屏幕掉线。** 每组 500 帧，仅启用双通道。首组完成后，在第二组中途收到 `WinError 31`，回退 BA 未能完成该帧。Windows Kernel-PnP 事件 1010 记录屏幕从 USB 总线消失，键盘主控没有重新枚举。服务等待屏幕启动后自动恢复，设备仍为 V6。对照结束时 `frames_ok=504`、`flips=365`，下次压测前降为 29 和 4，说明屏幕运行时重新初始化。触发原因尚未定位，失败轮单列，未并入完成轮的速度统计。

同样的 500 帧 × 4 组复测在 104.74 秒内完成，依次为 23.29、20.43、10.34、47.92 fps。加预热共 2,001 帧，1,501 次全屏翻页和 500 次区域拷贝，帧序号连续，无错误、溢出或单通道回退。

另做混合压测，每次发送一张中等细节全屏图，再在 `(80, 160)` 连发三张 320×64 频谱图，重复 1,000 次。4,000 次更新耗时 123.39 秒，平均每秒更新 32.42 次，其中全屏更新约每秒 8.10 次。全屏和区域耗时 P95 分别为 61.87 和 30.86 ms。含预热的 1,001 次翻页和 3,000 次区域拷贝都得到确认，无帧序号缺口、设备错误、接收溢出或单通道回退。两轮复测均未再次掉线，仍需排查首次掉线原因。

### 音乐页端到端帧率

在同一台 Windows x64 电脑和上述 V6 键盘上，用 Electron 离屏渲染内置页面，保留六页和后台预览缓存。测试进程读取本地缓存封面，用模拟曲目驱动切换和播放。两轮采用同样的图片与 JPEG 质量设置。每次前台画面得到固件确认后计一帧，合并同一画面的多个区域，排除后台缓存和静止后的精修。这里的帧率包含渲染、编码和发送，不代表液晶面板的扫描频率。

| 场景 | 优化前 fps | 优化后 fps | 帧间隔 P95 优化前 → 优化后 |
| --- | ---: | ---: | ---: |
| 沉浸封面流切歌 | 9.09 | 18.06 | 173 → 66 ms |
| 沉浸封面整张黑胶 | 12.68 | 31.80 | 110 → 40 ms |
| 播放器半露黑胶 | 11.93 | 41.37 | 117 → 42 ms |

切歌 8 次，按每次第一张过渡图到落定图的时间计算，平均从 454 ms 缩短到 270 ms，最长帧间隔从 178 ms 降至 78 ms。起点不包括音乐软件提供新曲目信息的延迟。两种黑胶各用 3 张封面，每张预热 3 秒后取约 10 秒。合计帧率为各段有效帧间隔总数除以对应的总时长。优化后这一轮各组均无设备报错、溢出或双通道回退。其他电脑、封面和系统的结果可能不同。

渲染桥短时复用本地连接，连续截图时加快离屏绘制，保留绘制同步。圆形唱片外框保持静止，常见的黑胶更新从 192×192 收紧到 176×176，保留全部发生变化的像素。

### 所有实时 HTML 页面的动画调度

内置和自定义页面共用同一套调度。无需标记页面类型或订阅特定数据源。数据源变化仍会让旧预览失效，只有画面实际变化才参与动画判断。原生媒体保留自己的播放时序。

- 静止时发现变化，按页面起始帧率快速补采。两次变化相隔不足 0.5 秒时，后台预览给前台动画让路 0.5 秒。中间采到重复画面也能识别低帧率动画。持续动画不会逐帧延长等待，换页立即结束等待。
- 页面按渲染和发送确认耗时自动调速。双通道可用时提高流水线利用率，回退单通道时恢复普通调速。页面设置的帧率上限仍然有效。
- 对照同一张 192×192 JPEG 时，更新 FB0 和 FB1 的中位耗时分别约为 30 ms 和 44 ms。V6 双通道下，连续出现两次较大的单区域动画，或整帧已处于动效画质时，才对当前缓冲区做一次只读诊断。仅当两个地址都确认是 FB1 时，才用一次正常的整帧显示切换到 FB0。后续继续发局部更新。纯色填充、小区域、多区域和静止后的精修跳过这项优化。已有 V6 无需重新刷写。

移除音乐页判断后，在同一台 Windows x64 电脑和 V6 键盘上按上节方法复测。额外使用一张不带 CSS 类、数据订阅或帧率声明的 Canvas 页面，单独显示旋转图形，取运动开始 2 秒后的 8 秒。停止后恢复到约每秒采样一次。

| 场景 | 原先按页面调度 fps | 通用调度 fps | 通用调度帧间隔 P95 |
| --- | ---: | ---: | ---: |
| 无声明 Canvas | 未测 | 28.87 | 61.36 ms |
| 沉浸封面流切歌 | 18.06 | 17.97 | 65.98 ms |
| 沉浸封面整张黑胶 | 31.80 | 31.43 | 40.42 ms |
| 播放器半露黑胶 | 41.37 | 40.20 | 45.84 ms |

这轮复测中，三种音乐场景的平均帧率比原先低约 0.5% 至 2.8%。四组共确认 3,137 次前台画面更新（含预热与精修），无设备报错、接收溢出、迟到帧或双通道回退。短时对照无法区分调度差异和系统负载波动。

### V6 掉线排查

故障发生在 2026-12-16 12:04:39.749（UTC+8）。系统仅记录屏幕接口消失，同一 USB 集线器下的键盘主控没有重新枚举。服务在 12:04:42 发现设备并等待开机，12:05:02 重新连接。与上次完整测试的结束值相比，下一次开始时固件累计成功帧从 504 降到 29，翻页从 365 降到 4，DMA2D 操作从 123 降到 3。结合[运行时初始化](../firmware/runtime.c)对计数器的清零操作，证据指向屏幕端重新启动。仅重开电脑端设备句柄不会使这些累计计数同时下降。

当时的日志先报 `WinError 31`，随后尝试 BA 重发，最后只保存 `HID write failed`。在离线测试中分别让 EP0 和 EP2 首次写入失败，均能重现最后一个错误覆盖最早错误的现象。不能据此倒推当时先失败的是哪条通道，也无法从写入失败判断重启由什么触发。

以每轮 500 张简单背景、500 张中等细节全屏图重复五轮，逐帧比对输入校验值。5,000 帧用时 230.13 秒，序号 6,167 至 11,166 连续，接收队列峰值 5/64，无设备错误、溢出或回退。这降低了固定输入触发故障的可能性，无法排除偶发问题。

启用增强诊断后，按首次失败的参数再次运行四组各 500 帧的双通道测试。2,000 帧用时 105.08 秒，序号 11,222 至 13,221 连续，无错误、溢出或回退。这两次定向复测之间恢复了桌面端显示，未再次出现屏幕 USB 移除事件。

这版原厂程序在实时补丁初始化前就检查并清除看门狗复位标志。V6 的状态和诊断应答没有保存启动时的[芯片复位状态](https://www.synwit.cn/uploads/soft/20250521/1-250521164935L8.pdf#page=59)。要进一步区分看门狗、供电异常和软件复位，需要在故障前开始采集屏幕启动串口日志，或在下一版固件里提前保存复位标志和软件复位原因。

[测速工具](../hwtest/bench_dual_hid.py)在失败文件的 `progress` 中保存补丁版本、初始设备计数、测试组、组内帧号和最后确认的序号。`failures` 按起因到后续错误的顺序列出已捕获的异常，双通道错误还标明阶段、时间和可用的系统错误码。可按时间与操作系统的 USB 事件交叉核对。

## V5 双通道实验版真机对照

在同一块 11 月内测版屏幕和 Windows 上，14.9 kB 全屏 JPEG 从 3.86 提升到 20.40 fps，320×64 区域从 15.66 提升到 47.85 fps。

屏幕为 `ZG06_2.31_V2.0`，内测版 App 去除 DFU 后缀。由 Bulk 版直接切换，406,526 B 全量回读一致，SHA-256 前缀 `1e02783e87a3dba7`。
系统只加载 HidUsb，保留原 VID/PID、单 HID 接口与 64 B Input/Output。新报告描述符声明 2048 B Feature。未验证 Aula Hub 或断电冷启动。

[真机对照工具](../hwtest/bench_dual_hid.py)使用同一个 SDK、固件、屏幕及预生成质量 85 的同一组 JPEG。
每档各 20 帧，普通 BA 的 ACK 窗口为 3，双通道按帧确认。耗时从 SDK 的 `show_jpeg` 或 `show_region` 调用开始，直到收到固件的显示完成事件。
包括主机检查、传输、设备校验、解码、全屏翻页或区域拷贝与应答，排除页面渲染、JPEG 编码和图像预生成时间。未用外部相机测量面板发光延迟。

| 内容 | 平均 JPEG 字节 | 普通 BA fps | 双通道 fps | 双通道平均耗时 ms | 双通道 P95 ms |
| --- | ---: | ---: | ---: | ---: | ---: |
| 480×360 简单背景 | 11,667 | 4.80 | 23.43 | 42.67 | 50.17 |
| 480×360 中等细节 | 14,897 | 3.86 | 20.40 | 49.01 | 61.95 |
| 480×360 密集细节 | 35,090 | 1.67 | 10.22 | 97.83 | 119.87 |
| 320×64 频谱区域 | 3,382 | 15.66 | 47.85 | 20.90 | 21.35 |

- 加上双通道预热帧，对照组共 161 帧，121 次翻页、40 次 DMA2D 区域拷贝。另做每档 100 帧双通道长测，四档依次为 22.91、20.42、10.32、47.92 fps。加预热共 401 帧，301 次翻页、100 次区域拷贝。两次的帧序号连续，错误和溢出均为 0。
- 最初的探针把区域更新计为翻页，误报计数不符。核对 [固件](../firmware/runtime.c)后改为分别对比 `flips` 和 `dma2d_ops`，再做上述对照和长测。
- 这些全屏样本均未达到 30 fps。页面实际帧率还取决于渲染、差分范围和动画调度。静态页面可以长期没有新帧。
- Mac 的 SDK 使用同一协议和 hidapi，同步 Feature 写入由单独的线程处理。此处为早期实验结果，V6 真机数据见上文。

### 使用与复测

已安装双通道固件时，直接在服务的 `device.dual_hid` 查看 `active`、成功计数 `frames` 和 `error`。大图需主机同时支持 2048 B Feature 和固件能力位 `0x400`。
[SDK](../sdk/src/neos75screen/dual.py)将图像前段分为每份最多 2036 B 的 Feature，尾段分为每包最多 51 B 的中断 OUT。双通道启用时，`serialized` 为真表示兼容模式，为假表示并发。两种模式都要收到带相同编号的完成事件才算成功。
小于 512 B 的帧、纯色填充、超过 172,800 B 的帧以及持久化操作不走双通道。可设置 `screen.use_dual_hid = False` 对照。
Windows V6 并发失败后，如果收到取消确认或带错误状态的完成回执，SDK 会用新帧编号串行重发一次。若上次传输结束状态不明，跳过同连接双通道重试。串行失败或无法重试时，连接仍可用就用常规 HID（BA）重发。
自动模式会在本机记录并发失败的 V6 固件构建，重连、手动恢复显示或重启应用后优先使用串行双通道。若串行也报错并在连接后 10 秒内掉线，本次服务运行期间该构建改用 BA。单纯拔线不会触发降速。

在「应用设置 → 高级 → 画面传输模式」可手动指定并发双通道、串行双通道或常规 HID。手动选择并发会重新尝试已记录过失败的构建，仍遵守平台和固件限制，并保留传输出错后的回退机制。切回自动会继续使用该构建的失败记录。
掉线满 60 秒后才重新发现屏幕时，等待时间延长到 85 秒。重试时再次在 10 秒内掉线，服务会暂停自动重连，保留首次故障供排查。
选择「屏幕固件 → 验证显示」即可在同一客户端重新验收。软件不会因掉线自动更换固件版本。
协议和断传处理见 [PROTOCOL](PROTOCOL.md)，仿真覆盖 [四个底包](../tests/integration/test_dual_hid.py)。

```powershell
sdk/.venv/Scripts/neos75ctl status --json
sdk/.venv/Scripts/python -B hwtest/bench_dual_hid.py --frames 20 --out comparison.json
sdk/.venv/Scripts/python -B hwtest/bench_dual_hid.py --frames 100 --dual-only --out long.json
```

在 Mac 上将 Python 路径改为 `sdk/.venv/bin/python`。工具临时暂停本地显示服务，检查屏幕唯一性，完成后恢复原来的运行状态。测试期间屏幕会显示样本图。

只在需要切换固件时使用 [刷写工具](../tools/patch_screen.py)。准备好[构建环境](../firmware/README.md)和原厂备份，退出 Aula Hub，保持供电。先用 `--dry-run` 核对目标镜像。实际刷写会擦除屏幕 App 区。
V6 正式版运行满 60 秒且 GUI 回调达到 1,000 次后，在双通道空闲时自动确认试运行。无需打开自定义页面。使用 `--restore` 可恢复原厂。

### 在客户端验证和排障

1. 升级结束后若屏幕回到 `DFU Bootloader V1.1`，保持供电并点「验证显示」。软件暂停推图，最多等待 190 秒，让屏幕自行返回正常接口。验证操作不进入 DFU、不擦写闪存。
2. 屏幕出现后先静默 20 秒。读取构建号和补丁能力，观察 65 秒，再核对接口和应答。单次握手不能证明屏幕已完成试运行。
3. 显示服务以新会话启动原有页面。请将旋钮切到自定义页面。收到前台画面的成功回执后，继续观察同一连接至少 10 秒。双通道已启用时还需双通道前台回执。后台缓存、旧会话、断线重连均不能代替验收。服务原先停止时，普通刷写只确认启动，可另点「验证显示」启动页面。
4. 展开「更新与诊断记录」，勾选「只看异常」，找到对应时间的操作并点「复制摘要」。这里显示最近 50 条本机操作与传输异常。不同连接的首个传输错误单独记录，别把其他连接的断线当成本次更新失败。
5. 需要完整时间线时，点「导出诊断记录」保存本地 JSON。记录包含升级阶段、底包构建号、版本和首次传输错误，排除页面内容、设备序列号、文件路径和访问凭据。如果没有检测到正常接口，请保留原厂备份和记录。

#### 恢复官方基准

先在「屏幕固件」点「一键救砖」。若仍无法启动，导出诊断记录。需要主动恢复时，在「高级选项 → 救砖方式」选择「恢复官方基准」，再点上方救砖按钮。使用 USB 数据线直连并退出 Aula Hub，全程保持供电。先看清确认框的目标，再决定是否写入。

- **9 月出厂版和公开版**共用官方 UI 419，基准为狼蛛云端 ID 420 原版（9 月 6 日 20:47:09）。首次使用需要联网，下载文件和完整镜像均按已登记摘要核验。选择此项会将出厂版切换到公开版。要保留原机版本，请改用「恢复原厂」。
- **11 月内测版**使用不同的外部资源。软件从已知镜像重建对应的内测原版，保留原有 DFU 后缀状态。如果 App 已损坏，需能找到与此设备匹配的唯一原厂备份。
- 已进入 DFU 时，软件只读核对引导程序和整套外部资源。即使 App 内容损坏，只要能确认属于公开版且无冲突构建信息，仍可使用云端基准。已损坏的快照单独保存。资源校验失败、设备无法进入 DFU 或无法确认兼容性时，软件会停止操作。

只擦写屏幕 App 所需的扇区。已有备份、引导程序、配置、外部资源和键盘主控保持不变。写入后全量回读，重启并两次核对型号、构建和未安装补丁的状态。若已是完整基准，直接等待启动并验收。验收通过后保持官方原版，点击「重新打补丁」可重新启用自定义页面。刷写前显示服务已停止时，可再点「验证显示」。

#### 手动选择补丁版本

在「屏幕固件」展开「高级选项」，从「指定补丁版本」选择目标。比如之前用 V4 正常，可以从 V6 直接点「强制刷入 V4」，核对目标后点「确认强制刷入 V4」。无需卸载客户端或先用 Aula Hub 刷回原厂。即使已安装同版，确认后也会重新擦写一次。刷写期间请保持 USB 连接和供电。

| 正式版 | 出厂版与 9 月公开版 | 11 月内测版（含去 DFU 后缀） | 主要区别 |
| --- | --- | --- | --- |
| V6 | 支持 | 支持 | 默认版本，双通道 HID |
| V5 | 支持 | 支持 | 单通道 HID，支持实时调光 |
| V4 | 支持 | 支持 | 单通道 HID，无实时调光 |
| V3 | 支持 | 无匹配构建 | 采用 V3 系列末版 V3l，无实时调光 |

如果屏幕已在 DFU，客户端会在读取备份后核对实际底包。强制刷写只跳过同版免刷判断，仍会校验设备、备份和目标镜像，保留原厂底包及 DFU 后缀状态。较短的旧版本会清理原补丁多出的扇区。无法匹配时停止写入，不自动改选其他版本。指定版本只对本次生效，下次常规升级仍以 V6 为目标。

刷写后可按上面的步骤核验启动和前台画面。若仍掉线，先导出诊断记录，避免反复擦写。V1、V2 属于早期开发版本，未列入可刷写的正式版。

命令行的 `--dual-hid` 只用于复现 V5 双通道实验版，该旧版还须在同一次上电内成功显示双通道图像才能确认试运行。

```powershell
firmware/.venv/Scripts/python -B tools/patch_screen.py --dry-run
firmware/.venv/Scripts/python -B tools/patch_screen.py --dry-run --release-version 4
firmware/.venv/Scripts/python -B tools/patch_screen.py --dry-run --restore --restore-source baseline
firmware/.venv/Scripts/python -B tools/patch_screen.py --verify-display
firmware/.venv/Scripts/python -B tools/patch_screen.py --dry-run --release-version 5
firmware/.venv/Scripts/python -B tools/patch_screen.py --release-version 5
firmware/.venv/Scripts/python -B tools/patch_screen.py
```

## 历史吞吐基线

前三轮只测 USB 收包、顺序和校验，使用独立测速固件。它们的日常显示仍用原 EP2，启动后测速关闭。
每个 64 B 测速块含 45 B 随机净数据。下表使用十进制 kB/s，未计入 USB 总线开销。吞吐不能直接换算成上述显示帧率。
Bulk 最高 764.9 kB/s，比并发 HID 的 744.6 kB/s 高 2.7%。选用双通道 HID 可保留单接口，不需要绑定 WinUSB。
如需完全保留原厂 USB 枚举，已测提速方案中只有 Windows 的 64 B EP0 Output 满足要求。

## 第三轮真机对照（复合设备）

刷写前读回的 App 与 wide 构建及其擦除填充相符。刷写后全量回读通过，HELLO 返回 `flags2=0x3ff`。
三种通道均用此固件。每组连续测三轮，每轮主通道 60,000 块，按总字节除以总时间计算。随机数据生成、主通道逐包预检、启停及轮间等待均在计时区外。并发组的 EP2 写入仍逐包检查，耗时计入成绩。
Bulk 用 [WinUSB 同步写入](../hwtest/bulk_winusb.py)，每批最多 64 KiB。HID 用原生 IOCTL，深度 4。

| 传输方式 | 三轮吞吐 kB/s | 合计用时 s | 合计吞吐 kB/s | 测速净数据 kB/s |
| --- | --- | ---: | ---: | ---: |
| 2048 B Feature | 706.4 / 710.3 / 708.5 | 16.262 | 708.4 | 498.1 |
| 2048 B Feature + EP2 | 744.5 / 746.1 / 743.2 | 16.921 | 744.6 | 523.5 |
| EP3 Bulk OUT | 765.0 / 764.9 / 764.6 | 15.061 | **764.9** | **537.8** |

并发组另计 EP2 收到的 16,865 块。Bulk 长测共 11,520,000 B，设备三轮首末包间隔分别为 5,019、5,020、5,022 ms。
连同预检、短测、批量对照，共 36 轮、701,065 块，其中 324,135 块走 Bulk。设备计数与主机一致，全部 CRC32 匹配，错误计数为 0。
结束后显示服务自动恢复，屏幕诊断 `overflow_count=0`。本轮未另做断电冷启动。

### Bulk 批量与等待时间

每档取 16,384 块的单轮结果。批量是一次主机写入的大小，端点最大包长始终为 64 B。

| 每次写入 | 调用数 | 吞吐 kB/s | 单次调用 P95 ms |
| --- | ---: | ---: | ---: |
| 64 B | 16,384 | 465.9 | 0.22 |
| 1 KiB | 1,024 | 695.4 | 1.62 |
| 4 KiB | 256 | 745.9 | 5.63 |
| 16 KiB | 64 | 759.1 | 21.70 |
| 64 KiB | 16 | 764.8 | 85.77 |

实时画面可从 4 KiB 开始。它达到了 64 KiB 档约 97.5% 的吞吐，单次同步调用的 P95 在 6 ms 内。这里的等待不含屏幕显示延迟。

### 枚举变化

[复合配置](../firmware/usb_bulk.h)保留 `5542:0001`，接口 0 继承 wide 的 HID，接口 1 新增厂商类 Bulk OUT `0x03`。配置长从 41 B 变为 57 B。
应用态 `bcdDevice` 改为 `0x0601`，枚举时在原序列号后加 `B`，区分原来的设备实例。未修改持久化序列号或 DFU 标识。
[Microsoft OS 1.0 描述符](../firmware/usb_ms_os.h)只为接口 1 声明 WINUSB 和接口 GUID。
Windows 会[缓存描述符查询结果](https://learn.microsoft.com/en-us/windows-hardware/drivers/usbcon/microsoft-defined-usb-descriptors)，
本机按[自动绑定机制](https://learn.microsoft.com/en-us/windows-hardware/drivers/usbcon/automatic-installation-of-winusb)加载了 usbccgp、HidUsb 和 WinUSB，三个节点状态均正常，未手动换驱动。

## macOS 测速工具兼容性

在 Apple Silicon Mac 上验证了 SDK、应用测试、[测速工具的 macOS 分支](../hwtest/ep0_macos.py)和模拟收发。实机加载了 hidapi 0.16.0 与 libusb 1.0.30，确认 hidapi 独占打开选项已开启。
测试 Mac 未接 Neos75，尚未验证实际设备的枚举、权限、端点路由和吞吐。表中的支持指工具已有实现。

| 方案 | macOS 发送方式 | 待确认项 |
| --- | --- | --- |
| EP2 普通 HID | hidapi Output，`ep2` | 用设备侧 EP2 计数确认实际路由 |
| 64 B EP0 Output | 未开放 `output`、`early`、`dual` | [hidapi 的 macOS 实现](https://github.com/libusb/hidapi/blob/hidapi-0.16.0/mac/hid.c) 共用 Output 路径，无法指定这份报告必须走控制端点 |
| 1024 / 2048 B Feature | hidapi `send_feature_report`，支持 `feature`、`feature-late` | 对照 HID 描述符和 HELLO 长度，再查设备 CRC 与计数 |
| 2048 B Feature + EP2 | `feature-dual`，共用一个 HID 句柄 | 两路实际吞吐与是否被主机串行调度 |
| EP3 Bulk | libusb 只申请接口 1，HID 保留接口 0 | 接口权限、USB 会话匹配及实际写入 |

Mac 端用 IORegistry 将 [hidapi 路径](https://github.com/libusb/hidapi/blob/hidapi-0.16.0/mac/hid.c#L535-L547)和 [USB 会话](https://github.com/libusb/libusb/blob/v1.0.30/libusb/os/darwin_usb.c#L1365-L1386)关联，在 [libusb 申请接口](https://github.com/libusb/libusb/blob/v1.0.30/libusb/os/darwin_usb.c#L1696-L1718)前核对同一屏幕的两个接口和活动配置。
找不到唯一设备、接口尚未发布或端点不符时停止。工具不主动更换配置或分离 HID 驱动。Windows 的 HidD、IOCTL 和 `--matrix host` 不适用于 Mac。

先退出 Aula Hub，重启后至少等待 20 秒。下列命令适用于已刷入 bulk 实验版的屏幕。wide 也可测两种 Feature 模式，lab 仅支持其中单路模式。
Bulk 需要提供 `libusb_get_session_data` 的 libusb，可用 Homebrew 安装。先确认一轮短测的 `ok`、计数和 CRC，再扩展到长测。

```sh
sdk/.venv/bin/python -B hwtest/bench_ep0.py --mode feature --sender precheck --counts 1 128 4096 16384
sdk/.venv/bin/python -B hwtest/bench_ep0.py --mode feature-dual --sender precheck --counts 1 128 4096 16384
sdk/.venv/bin/python -B hwtest/bench_ep0.py --mode bulk --sender precheck --counts 1 128 4096 16384
sdk/.venv/bin/python -B hwtest/bench_ep0.py --matrix lab --counts 1 128 4096 8192
```

## 第二轮真机对照

所有单位用十进制 kB/s。每组取三轮相同大小的长测，按总字节除以总时间计算，排除预检、预生成、启停和轮间等待。
各行用原生 IOCTL、请求深度 4。每个通道有独立的序号、包数与 CRC32，合计包含两条通道的实际接收字节。

| 传输方式 | 每轮 EP0 块数 | 三次报告吞吐 kB/s | 合计 kB/s | 测速净数据 kB/s |
| --- | ---: | --- | ---: | ---: |
| 64 B Output + EP2 | 16,384 | 317.0 / 313.0 / 314.6 | 314.9 | 221.4 |
| 1024 B Feature | 60,000 | 677.0 / 680.3 / 681.4 | 679.5 | 477.8 |
| 2048 B Feature | 60,000 | 709.0 / 704.5 / 707.4 | 707.0 | 497.1 |
| 2048 B Feature + EP2 | 60,000 | 743.2 / 744.2 / 747.6 | **745.0** | **523.8** |

最快组合共用时 16.915 秒，EP0 收到 180,000 个 64 B 块，EP2 收到 16,891 包，全部通过。并发使吞吐增加约 5.4%，
代价是需要两路数据同步。推荐先用单路大报告做图像原型，保留 EP2 给控制和回复。该建议只适用于可以新增 HID Feature 的场景。

### 主机开销与队列

[Python 测速入口](../hwtest/bench_ep0.py)与[原生发送器](../hwtest/ep0_native.c)共用一个独占句柄。
普通 Python 每块在计时区内执行 PacketGuard，预检和原生模式在计时开始前逐块校验。
原生模式每批至多 2,048 个块，C 层另查一次头、会话编号、序号和校验和。表格同列用两次等长计时的合计吞吐。
Output 用第一代实验固件，每轮 8,192 块。Feature 用 lab，每轮 16,384 块。

| 发送方式 | 64 B Output | 1024 B Feature |
| --- | ---: | ---: |
| Python 同步 | 261.3 | 659.1 |
| Python 提前校验 | 266.7 | 678.2 |
| 原生 HidD 同步 | 251.0 | 681.3 |
| IOCTL 深度 1 | 269.5 | 682.2 |
| IOCTL 深度 2 | 274.4 | 682.4 |
| IOCTL 深度 4 | 269.4 | 685.0 |
| IOCTL 深度 8 | 279.8 | 681.0 |

请求窗口只是提交上限，Windows 可能串行处理。异步延迟从提交算到主机取回，包含排队时间。
深度增加的收益有限，最大的增益来自一次 `SET_REPORT` 包含 16 或 32 个连续数据包。
全速 EP0 的单个数据包仍为 64 B，多个数据包共用 SETUP 和状态阶段，见 [USB 2.0 §5.5.3](https://www.pjrc.com/tmp/usb20.pdf#page=67)。
系统仍用 HidUsb，设备路径经两级通用 USB 集线器，未实测物理换口。

### 设备接收与异常记录

- 在 wide 上用 Python 发送 8,192 个块，普通 64 B Output 为 252.3 kB/s，中间包先发状态再计算 CRC 为 262.2 kB/s。2048 B Feature 每块计算完 CRC 再重新使能 OUT 为 676.2 kB/s，先重新使能再计算 CRC 为 683.4 kB/s。差值小且有波动。每次都先从 FIFO 拷到私有缓冲，最后一块始终先提交累计校验和计数。
- **首次 EP2 无流控长测失败。** lab 把 EP2 数据排进原 GUI 队列。连续提交 4,096 包时设备只确认前 804 包，标记 1 次错误，64 槽队列已满，诊断溢出累计 1,308。此轮未计入有效吞吐。增加每 48 包等待同队列 HELLO 后通过，8,192 包约 27.2 kB/s。
- wide 在 HID 任务中直接校验测速专用子命令，控制命令保留 GUI 路径。4,096 和 8,192 包连续发送均通过，分别达到 63.4 和 64.0 kB/s。结束时显示服务已恢复，诊断溢出为 0。
- 第二轮先做了[复合设备仿真](../tests/integration/test_usb_composite.py)。 模拟器将配置从 41 B 扩展到 57 B，增加独立接口和 EP3 Bulk OUT。原厂初始化能解析新端点，但 SET_CONFIGURATION 仅使能 EP2，EP3 的接收中断没有读取 FIFO 或清除完成状态。第三轮在固件中补齐接收中断和会话控制后，完成了真机测试。
- 仍用表驱动 CRC32。没有在中断和原厂任务之间共享硬件 CRC 的独占性证据，未改 CRC 时钟和寄存器。

## 第一轮真机基线（仅 64 B Output）

屏幕为 `ZG06_2.31_V2.0`，底包为 11 月内测版（去 DFU 后缀）。刷前快照与普通 V5 镜像加擦除填充逐字节相同，
刷后全量回读与实验镜像相同。两个镜像的 SHA-256 前缀分别为 `8f5b88f15e26d02c` 和 `6f5af7f85891a44a`。
普通 V5 的 HELLO 返回 `flags2=0x3F`，工具在发送任何 EP0 测试数据前退出。实验版返回 `0x7F`。

| 每轮报告数 | 主机用时 ms | 设备首末包间隔 ms | 包/s | 报告 kB/s | 测速净数据 kB/s | 调用 P50 / P95 µs |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 100 | 22.53 | 23 | 4,439 | 284.1 | 199.8 | 199.8 / 303.3 |
| 1,000 | 234.44 | 234 | 4,265 | 273.0 | 191.9 | 204.5 / 336.0 |
| 5,000 | 1,228.27 | 1,228 | 4,071 | 260.5 | 183.2 | 213.6 / 354.2 |
| 10,000 | 3,098.41 | 3,099 | 3,227 | 206.6 | 145.2 | 250.6 / 409.7 |
| 10,000 | 2,805.85 | 2,806 | 3,564 | 228.1 | 160.4 | 249.0 / 374.1 |
| 10,000 | 2,708.39 | 2,709 | 3,692 | 236.3 | 166.2 | 241.5 / 364.0 |
| 60,000 | 15,664.28 | 15,664 | 3,830 | 245.1 | 172.4 | 231.3 / 366.7 |

两次运行各有一次单包预检，合计 **96,102 包**。每轮发送数与设备接收数一致，错误计数为 0，整轮 CRC32 匹配。
最长一轮 CRC32 为 `49B165B7`，P99 为 444.3 µs。合并四轮至少万包的计时，90,000 包共 24.277 秒，
平均 **237.3 kB/s**。测速结束后服务自动恢复，原页面在更新，诊断 `overflow_count=0`。

- 这里 1 kB = 1,000 B。每个报告 64 B，其中 45 B 是随机净数据。报告速率不含总线协议开销、Windows 的前导 ID 字节和 EP2 控制包。
- [测速工具](../hwtest/bench_ep0.py)预先构造随机报告和期望 CRC32。主机计时包括每包白名单检查和同步发送，不包括预生成、启停和轮间等待。延迟分位数只量发送调用。设备用毫秒时钟记录首包和末包，两者相差一个包间隔的计时口径。
- 这里比较的是同样 64 B 的报告吞吐和 EP2 的 64,000 B/s 理论预算。短测波动较大，结果只代表这台 Windows 主机、这条 USB 路径和当前同步实现。

## 普通 V5 的真机枚举与原厂代码

刷写前，Windows 通过 [Hub 连接信息查询](https://learn.microsoft.com/en-us/windows-hardware/drivers/ddi/usbioctl/ni-usbioctl-ioctl_usb_get_node_connection_information_ex)
读取屏幕所在端口，服务通过 `neos75ctl status --json` 报告内测版底包、协议 2、补丁 5。

| 检查项 | 结果 |
| --- | --- |
| Windows 的端口和驱动 | `5542:0001`，HidUsb，Speed = 1（Full-Speed），EP0 最大包 64 B |
| 两条已打开的管道 | 中断 OUT `0x02`、中断 IN `0x82`，均为 64 B，`bInterval=1`。IN 只能回传 |
| 三个 V5 构建离线执行 GET_DESCRIPTOR | 配置长 41 B，接口 0 为 HID，端点参数与真机一致。34 B 报告描述符，Usage `FF60:61`，Input、Output 各 64 B，无 Report ID、无 Feature |
| 只读诊断 `neos75ctl screen diag --json` | 约 32 秒内区域更新计数增加 325，RX 历史峰值 64/64，TX 峰值 3/32，`overflow_count` 保持 8。该计数同时包含错误包长和队满，无法归因于当前页面 |

[SWM341 手册第 62 页](https://www.synwit.cn/uploads/soft/20250521/1-250521164935L8.pdf#page=62)的 USBPHYCR 明确排除 High-Speed。
USB 版本号 2.00 不代表协商到 480 Mbit/s。这个屏幕按 Full-Speed 12 Mbit/s 工作。
按 [USB 2.0 §5.7.4](https://www.pjrc.com/tmp/usb20.pdf#page=79)，现有单路中断 OUT 每 1 ms 一次，
报告预算为 64,000 B/s。提高主机排队深度只能减少漏掉的轮询机会。

### 为什么不能直接换 API

[HID 1.11 §4.4、§7.2.2](https://www.usb.org/sites/default/files/hid1_11.pdf#page=62)
定义了通过默认控制管道发送 Output 的办法。同一个 64 B 报告，SETUP 为
`21 09 00 02 00 00 40 00`（接口 0，报告类型 2，ID 0）。Windows API 的首字节 0 不计入数据阶段。
[USB 2.0 表 5-2](https://www.pjrc.com/tmp/usb20.pdf#page=70)给出空总线、忽略位填充时的理论预算，
每毫秒 13 笔 64 B 控制传输，即 832,000 B/s。它没有计入主机调用、Hub 调度、固件响应和其他流量，
也不保证服务频率。该数值适用于每次控制请求仅传一包的情况。

下面的地址来自普通 V5 镜像，单位为 MCU 虚拟地址。[离线实验](../tests/integration/test_hid_ep0.py)先执行 scatter-load 解压初始化数据，
再执行 USB 初始化中注册描述符和回调的片段。SETUP 直接进入原厂分发函数，测试逐项确认回调命中和寄存器写入。

| 底包 | V5 release SHA-256 前缀 | 初始化数据表项 | SETUP 分发 | HID 类回调 | EP0 OUT 数据处理 |
| --- | --- | --- | --- | --- | --- |
| 出厂版 | `f1f4698f` | `0x4845C` | `0xB4C4` | `0x9390` | `0xAFB0` |
| 云端版 | `c540774d` | `0x481B0` | `0xB4D0` | `0x9390` | `0xAFBC` |
| 11 月内测版，去 DFU 后缀 | `8f5b88f1` | `0x66180` | `0xB4E4` | `0x93B0` | `0xAFD0` |

- **原厂回调收到 Output 后直接返回**，没有安排 OUT 接收。强制模拟未声明的 Feature 只看到零长度 IN，仍未准备接收。现有的 `rt_usb` 和 `rt_ba` 不会收到这份报告。
- **补齐接收逻辑后，解码入口的 JPEG 与原图文件逐字节一致。** 测试用 Python 替代类回调并模拟完成处理，原厂 Thumb 代码负责准备端点、读取模拟 FIFO、写入暂存区和安排零长度 IN。测试把完整报告串行交给 `rt_ba`。SDK 仍经过 `PacketGuard`。Pillow 13.0.0 生成的 11,168 B 全屏 JPEG 共 184 个 BA 报告，SDK 收到了成功的 frame-done。
- **没有流控时，第 97 包入队失败。** 在模拟器里先送 64 包，执行一轮 GUI，队列剩 32 包。再送 32 包填满，第 97 包已安排 USB 状态 IN，下一轮 GUI 仍记录错误 04。设备需要在确认前预留接收空间。

模拟器没有运行完整 USB 初始化、总线中断时序、主机调度或真实 JPEG/LCD 外设。正常路径每包执行三轮 GUI，只验证内容和 ACK 逻辑。
REA 对内测版构建目录的清单证据为 `ev_bc592e8be6f86195161f4bf141e231e76b9cd8affa20b4d93f5c2928ea970aee`，仅用于核对文件身份。
当前 Windows REA/Ghidra 适配器不接受裸 ARM 镜像。函数定位和行为判断来自 Capstone 与 Unicorn，未把静态清单当作执行证据。

## 30 fps 的实际预算

第三轮长测的 Bulk 吞吐折合每帧约 25.5 kB，扣除当前测速协议开销后为 17.9 kB。要传输每帧 20,286 B 的 JPEG，30 fps 至少需要 608.6 kB/s 图像净数据。实际图像协议的封装和设备侧处理会改变结果。

按第一轮 60,000 包的 3,830 包/s 估算，30 fps 每帧只能用约 127 个报告。
即使将来 BA 复用这条路径，且能保持相同包速，平均 142.1 包的合成图也只有约 27 fps 的纯传输预算，
333 包的 JPEG 约 11.5 fps。实际还需留出流控、解码和显示的时间。

[SDK 分包](../sdk/src/neos75screen/protocol.py)每帧先发一个起始包，每个数据包最多 62 B，每 4,096 B 用 67 包且带块尾 CRC。
大块连续传输的净载上界约为 `1000 × 4096 / 67 = 61,134 B/s`，还要扣起始包、帧头和等待。
下表用 [V5 样本生成器](../hwtest/run_v5.py)的默认参数和 Pillow 13.0.0 离线分包。
最后一列按 30 fps 反推平均每个 OUT 可用的时间，尚未扣掉解码、排队和等待确认。

| 样本 | 含帧头的平均字节 | 平均 OUT 包/帧 | EP2 纯传输上限 | 30 fps 所需平均间隔 |
| --- | ---: | ---: | ---: | ---: |
| 20 张全屏合成图，质量 85 | 8,598.6 | 142.1 | 7.04 fps | ≤235 µs |
| [历史全屏 JPEG](HWTEST.md)，按 20,286 B 同长度估算 | 20,299 | 333 | 3.00 fps | ≤100 µs |
| 40 张 320×64 频谱 JPEG，质量 85 | 3,406.3 | 56.45 | 17.71 fps | ≤591 µs |
| 25 个纯色矩形的 UF 命令 | 254 | 6 | 仅占 6 ms/帧 | ≤5,556 µs |

[固件](../firmware/runtime.c)中显示双缓冲和接收缓冲分开。V5 只有一个组帧槽，输入环 64 包，
激活时目标 5 ms 执行一次 GUI，每次最多处理 32 包、发 1 条回复。按此节拍理想上限为 6,400 包/s，
连续 BA 净载约 391 kB/s，回报约 200 条/s。20,286 B JPEG 跑 30 fps 要 9,990 包/s 和 180 条回复/s，
仅提速 USB 仍会积压。若换成整 20 KiB JPEG，加 13 B 头后每帧还多一次块确认，共需 210 条回复/s。
V5 已有 DMA2D 纯色填充。频谱类页面值得先提高 [UF 识别率](../sdk/src/neos75screen/live/regions.py)，
混色差异框目前会回退到 JPEG。表里的 UF 是直接构造命令的成本，不代表 HTML 页面能自动命中。

## 早期实验固件和测速协议

| 构建选项 | flags2 | 测速通道 | 本机镜像 SHA-256 前缀 |
| --- | --- | --- | --- |
| 普通 V5 | `0x03f` | 无 | `8f5b88f15e26d02c` |
| `--ep0-bench` | `0x07f` | 原枚举，64 B Output | `6f5af7f85891a44a` |
| `--ep0-lab` | `0x0ff` | 新增 1024 B Feature，EP2 测速经 GUI | `d9c07ccde15265c8` |
| `--ep0-wide` | `0x1ff` | 新增 2048 B Feature，EP2 测速直收，可与 Feature 并发 | `dc0828c210d10312` |
| `--ep0-bulk` | `0x3ff` | wide 加厂商接口 1、EP3 Bulk OUT 和 WinUSB 自动绑定 | `c5ba691e2738f529` |

`lab`、`wide` 和 `bulk` 在返回 HID 报告描述符时核对并改写其 RAM 副本。保留 34 B 长度、VID/PID、Usage、无报告 ID、原有 64 B Input/Output 和全部原端点。
**报告描述符的内容有变化，无法保证 Aula Hub 兼容性。** 仅验证了控制写，未实现新的 Feature 读回功能。原厂 GET_REPORT 仍拒绝读取。
Windows 端对照 HELLO 和系统解析的 Feature 长度。任一不符，在发送测速数据前停止。

普通 V5 和实验版的指纹保留用于升级和还原。`ep0` 变体单独登记四个镜像指纹，在 USB 中断内改接 SETUP 和 EP0 OUT 两个分支，保留原有中断清除和成功判断。只有空闲时才能开启测试。其他请求继续走原厂处理，参考[芯片厂商的控制写示例](https://github.com/Synwit-Co-Ltd/SWM341_Lib/blob/739ab8dfb242a400514b4a988b59c99c3c04c8d3/USBD/VCOM_Serial/APP/vcom_serial.c#L75-L87)。

1. **准入。** 工具暂停本地显示服务，独占唯一的屏幕 HID 接口。通过 EP2 重新查询 HELLO，须为协议 2、补丁 5 且 `flags2 & 0x40`。这个位只表示支持。微软[提示不支持的设备可能失去响应](https://learn.microsoft.com/en-us/windows-hardware/drivers/hid/sending-hid-reports)，不要直接对普通 V5 调用 `HidD_SetOutputReport`。
2. **开始。** EP2 实时子命令 `0x0A` 的参数为 `E0B1`、操作字节、非零会话编号、块数（1–60,000）。编号和块数为小端 32 位。操作 1–8 分别对应 `output`、`early`、`feature`、`dual`、`ep2`、`feature-late`、`feature-dual` 和 `bulk`。控制和数据都经过 [PacketGuard](../sdk/src/neos75screen/guard.py) 的单轮白名单。
3. **接收。** 精确匹配上述 SETUP 后，EP0 接收 64 B 实时报告，子命令 `0x0B`，参数为 `E0B1`、会话编号、从 0 开始的序号和 45 B 随机数。设备核对包长、标记、会话和序号，在中断内对完整报告累计 CRC32，再提交零长度状态 IN。数据不进 BA 队列，不触发绘图。
4. **大报告与并发。** Feature 使用 `21 09 00 03 00 00 00 04` 或 `21 09 00 03 00 00 00 08`。每份报告含 16 或 32 块，收到最后一块才提交整份计数和 CRC。EP2 数据子命令为 `0x0C`，有单独的序号、计数和 CRC。并发测量在 EP0 完成时停止提交 EP2，等待在途写入结束后结算。
5. **Bulk。** 仅操作 8 开启 EP3，接收子命令 `0x0D`，每块的标记、会话、序号和 CRC 口径与 EP0 相同。此时停用 EP0 测速接收。EP3 和 EP2 共用接收 FIFO，固件在清除完成标志前复制当前包。控制与回复仍走 EP2。
6. **结束。** 包数到限、异常包、3 秒无进展、重新读取设备描述符、实时进入或离开都会关闭相应接收。EP2 以操作字节 0 和相同的编号、包数及预期 CRC32 取回计数、错误数、CRC32 和首末时间。子进程 8 秒无进展会被终止。工具释放接口后恢复原先运行的服务。

## 在 Windows 上复测

先退出 Aula Hub，屏幕重启后至少等 20 秒。工具自动补一次单报告预检，标准输出为 JSON，诊断写入标准错误。
`--counts` 使用 64 B 块数，Feature 应选 16（lab）或 32（wide 和 bulk）的倍数。原生模式需要 Windows clang 和 Windows SDK 或 MinGW-w64 GCC，工具在临时目录构建并清理 DLL。

已装 bulk 时可用以下命令复测批量和三轮长测。

```powershell
sdk/.venv/Scripts/python -B hwtest/bench_ep0.py --matrix bulk --sender precheck --counts 1 128 8192 16384
sdk/.venv/Scripts/python -B hwtest/bench_ep0.py --mode bulk --sender precheck --bulk-blocks 1024 --counts 1 60000 60000 60000
```

已装 wide 或 bulk 时可直接复测 HID 长测和对照组。lab 支持除 `feature-dual` 外的这些命令。

```powershell
sdk/.venv/Scripts/python -B hwtest/bench_ep0.py --mode feature --sender ioctl --depth 4 --counts 1 60000 60000 60000
sdk/.venv/Scripts/python -B hwtest/bench_ep0.py --mode feature-dual --sender ioctl --depth 4 --counts 1 60000 60000 60000
sdk/.venv/Scripts/python -B hwtest/bench_ep0.py --mode dual --sender ioctl --depth 4 --counts 1 128 16384 16384 16384
sdk/.venv/Scripts/python -B hwtest/bench_ep0.py --matrix host --mode feature --counts 1 128 16384 16384
sdk/.venv/Scripts/python -B hwtest/bench_ep0.py --matrix lab --counts 1 128 4096 8192
```

全部实验版均支持普通 Output 和主机发送器对照。

```powershell
sdk/.venv/Scripts/python -B hwtest/bench_ep0.py --counts 1 100 1000 5000 10000 10000 10000
sdk/.venv/Scripts/python -B hwtest/bench_ep0.py --counts 1 60000
sdk/.venv/Scripts/python -B hwtest/bench_ep0.py --matrix host --counts 1 128 8192 8192
sdk/.venv/Scripts/neos75ctl status --json
sdk/.venv/Scripts/neos75ctl screen diag --json
```

仅在需要切换固件时使用下面的命令。按上表选择一个构建选项。准备好[构建环境](../firmware/README.md)，离线检查时可用 `--input` 指定对应的原厂 App 备份。实际刷写会擦除屏幕 App 区，保持供电和连接，等待脚本完成备份、写入、回读及重启验收。

```powershell
firmware/.venv/Scripts/python -B tools/patch_screen.py --ep0-bulk --dry-run
firmware/.venv/Scripts/python -B tools/patch_screen.py --ep0-bulk
```

**上述 `--ep0-*` 测速版首次刷入后需在同一次上电中成功校验至少一轮 64 块或更多的传输。** bulk 构建要求该轮用 Bulk，其他测速构建要求 EP0 单通道。还需运行满 60 秒且 GUI 回调达到 1,000 次，才会调用原厂试运行确认。只测单包、双通道或 EP2 无法满足条件。若验证失败，保持供电，用当前仓库的脚本刷入 V6 正式版。选项 `--restore` 的目标是原厂固件。

```powershell
firmware/.venv/Scripts/python -B tools/patch_screen.py --force
```

## 离线验证

在已有 SDK、Pillow、Unicorn 和 pytest 的 firmware 虚拟环境中运行。默认读取 `firmware/build` 的 release 构建。
可将 `NEOS75_USB_BUILD` 指向其他目标独立的构建目录，目录需包含对应的 `neos75_rt_release.bin` 和 `.json`。

```powershell
firmware/.venv/Scripts/python -B -m pytest -q -p no:faulthandler tests/integration/test_hid_ep0.py tests/integration/test_ep0_bench.py tests/integration/test_ep0_lab.py tests/integration/test_usb_composite.py tests/integration/test_usb_bulk.py
firmware/.venv/Scripts/python -B -m pytest -c firmware/pytest.ini -q firmware/tests/test_ep0_flasher.py
sdk/.venv/Scripts/python -B -m pytest -q sdk/tests/test_bench_ep0.py sdk/tests/test_ep0_native.py sdk/tests/test_ep0_macos.py sdk/tests/test_bulk_winusb.py
firmware/.venv/Scripts/python -B -m pytest -q tests/integration/test_dual_hid.py
sdk/.venv/Scripts/python -B -m pytest -q sdk/tests/test_dual_transport.py sdk/tests/test_dual_frames.py
```

[中断测试](../tests/integration/test_ep0_bench.py)从发布镜像还原原厂镜像，现编实验版，验证指纹、还原结果和 USB 中断分支。
出厂版、云端版和内测版两种后缀状态均通过仿真。真机数据仅覆盖上文的内测版和 Windows。
