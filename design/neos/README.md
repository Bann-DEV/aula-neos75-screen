# Néos theme

Live widgets drawn on the official Neos75 page artwork, in MiSans like the stock firmware. The artwork is not
in git: run `python tools/ui_pack.py` once to download the official screen UI pack (Aula Hub file 419) and
unpack its 96 JPEGs into `design/official/jpg` (page backgrounds, the page 1 / page 6 animations, the boot
ring sequence, the default wallpaper). Official artwork stays out of git.

| widget | stock page used | live content |
|---|---|---|
| `neos_clock.html` | Page 3 (timer) | weekday, date, ISO week; HH:MM:SS in the lower panel; "Timer Mode" pill replaced by "Clock" |
| `neos_system.html` | Page 1 | CPU, GPU, memory with chrome hairlines; GPU temperature, disk, download |
| `neos_player.html` | Page 4 | 默认为半出黑胶，可切换到精装方封或原版（`cover=vinyl\|card\|off`）。保留键盘状态栏，显示曲目信息和播放进度 |

Use `sdk/.venv/Scripts/python -m neos75screen.cli widgets --pages neos_clock,neos_system,neos_player` to try these
three pages for one session. Without `--pages`, the runner uses your saved selection or the
[default rotation](../../README.en.md#built-in-pages). Each widget follows the stock pages in the screen knob's cycle.
On older firmware they share one slot and a press switches between them.

All three keep the stock status bar alive (`status.js`): keyboard battery percent, a green dot while charging
and a red dot under the active connection (Bluetooth / wired / 2.4G), at the stock positions and colours. The
values come from `Screen.keyboard()` (firmware with HELLO flags bit 1, PROTOCOL.md 5.3b), polled every 5 s;
previews take `?kb_battery=57&kb_charging=1&kb_link=5` (`kb_battery=none`: not reported, all dots grey).

## Pages are web pages

Any 480x360 HTML page is a page of the screen knob's cycle: put it in `design/neos` (or `design/widgets`,
or `--folder`) and select it. Pages read live data from `../widgets/data.js` (`window.neos75Update`), may use
`neos.css`, the official artwork, and `status.js` (page number pill; keyboard status where the background
has the status bar; `<body data-status="off">` for pages without it), or none of them.

- `neos75 pages --list`: the library; `neos75 pages a b c`: select (at most 8, Page 7 onwards); a running
  `neos75 widgets` follows the change within a second, no restart, no flashing.
- Options per entry as a query string, e.g. `neos_photo?src=D:/pictures/a.jpg&full=1`.
- Live HTML pages start at 12 fps by default. The runner adjusts the rate up or down based on rendering
  and frame acknowledgement times. The software limit follows the firmware's 15 ms redraw interval.
  The LCD refresh rate is unmeasured.
- 内置和自定义 HTML 页面都按画面变化自动调速。动画开始时后台预览会短暂让路。
  页面无需声明动画类型、添加 CSS 类或订阅数据源。帧率设置仍可用于限制上限。
- Optional `<body>` attributes `data-fps` and `data-max-fps` set the starting rate and ceiling. Set both
  to the same value for a fixed target. After 2 s without sustained motion the runner polls less often,
  with extra samples to detect an animation starting again.
- Advance animation by `DATA.frame.dt_ms` only when `DATA.frame?.active`. The first frame on entry or resume
  has zero elapsed time. Cache updates are inactive. Previews and option redraws may have a null frame.
- With `<body data-knob-input>`, the active page receives `{knob, gesture}` events in `DATA.frame.inputs`
  only for gestures the user maps to `page_input`. Keep page navigation available and leave bindings to the user.
- `<body data-audio>`: the page reads `spec` / `lvl_l` / `lvl_r`; the audio loopback capture runs only while
  such a page is on the screen.
- `<body data-feeds="...">`: opt into incremental per-page feeds (`traffic`, `keymap`, `weather` / `weather:{city}`,
  `calendar`, `audio`, `lyrics`, `media_history`, `typing`, `timer`, `state:<slug>` / `state:{channel}`, `status` / `status:{channel}`, `agent:{channel}`, `custom:<slug>` / `custom:{channel}`)
  delivered in `DATA.feeds` (helper `widgetFeed(name)`). Unsubscribed pages never receive `feeds`. Built-in pages are authorized
  by canonical path; custom pages can subscribe to `traffic`, `weather*`, `timer`, `state:*`, `status*`, and `custom:*` by default, or opt into
  sensitive feeds (`keymap`, `calendar`, `audio`, `lyrics`, `media_history`, `typing`, `agent*`) via `settings.feed_grants`.
- `<meta name="neos75:credits">` / `<meta name="neos75:credit">`: optional page attribution shown in the desktop page drawer (`[{"label":"灵感来源","text":"...","url":"https://..."}]` or plain text; only `https://` links are clickable). All stock-artwork pages credit designer **MSH**, the 12 extended pages & Cover Flow style credit community member **coolmanman**, and third-party adaptations credit their original MIT authors (see [`../SOURCES.md`](../SOURCES.md)).
- `<meta name="neos75:actions">` & `<body data-control="...">`: declare interactive page actions (`[{"id","label","triggers":[...]}]` or compact `{"primary":"..."}`) that surface directly as buttons under the desktop live preview and bind to the 8 reserved Screen Action slots (`screen:primary`–`screen:right`, mapped onto any key/Fn combo in `按键映射` →「屏幕控制」`F16`–`F23` or filled via `填充 Fn 屏幕预设`, or onto PC knob actions `screen_primary`–`screen_right`). Pairing `data-feeds="state:my_app" data-control="state:my_app"` turns any custom HTML page into a persisted, hardware-controlled stateful page with zero Python backend code:
  ```html
  <meta name="neos75:actions" content='[
    {"id":"increment","label":"+1","triggers":["screen:primary"]},
    {"id":"decrement","label":"−1","triggers":["screen:prev"]},
    {"id":"reset","label":"清零","triggers":["screen:secondary"]}
  ]'>
  <body data-status="off" data-feeds="state:my_app" data-control="state:my_app">
  <!-- Read widgetFeed("state:my_app")?.data in window.render() -->
  ```
  Pages without `data-control` receive matched actions in `DATA.frame.actions` (`[{action, trigger}]`).

| page | layout | content |
|---|---|---|
| `neos_hifi_clock` | left strip (stock page 5) | chrome-bezel dial, red second hand, date window |
| `neos_hifi_meters` | stock page 6 | CPU/GPU VU meters, memory/temp/disk/net faders |
| `neos_hifi_player` | left strip | 84×84 封面替换左侧圆环（`cover=0` 关闭），右侧保留完整的曲目信息区、24 段实时频谱、进度与播放控制 |
| `neos_hifi_lyrics` | whole screen, no pill | Hi-Fi 播放器（歌词版），显示双语歌词、24 段频谱和左右声道电平。`cover=0` 隐藏封面，`trim` 可微调歌词时间（−0.3 至 +0.3 秒，负值提前，正值延后） |
| `neos_nixie` | stock page 2 | millennium segment clock in the glass capsule, silver-blue glow |
| `neos_cassette` | whole screen, no pill | 显示封面与封面取色默认都开启。`cover=0` 隐藏贴纸，`tint=0` 保留原色，两项可以组合 |
| `neos_cover` | whole screen, page pill | 默认封面流，可切换大封套或黑胶唱盘（`style=coverflow\|stage\|platter`）。订阅 `media_history` 展示最近播放历史封面；大封套播放时显示 16 段迷你频谱 |
| `neos_pomodoro` | whole screen, page pill | 专注计时（默认待开始，后台持久化 `timer` 数据源），支持 25/5/15 分钟周期、预览控制栏与硬件屏幕控制键，可选自动联动状态灯牌 |
| `neos_vu` | whole screen | 左右声道输出峰值（dBFS）与 24 段频谱。`spec=0` 隐藏频谱，仍需采集系统音频 |
| `neos_worldclock` | whole screen, page pill | 四城或双城（`layout=dual`），可选 12 小时制（`h12=1`） |
| `neos_onair` | whole screen | 无边框玻璃状态灯牌（`mode=onair\|meeting\|focus\|away`，`sub` 自定义附言），支持预览控制栏 / 屏幕控制键切档与 `PUT /api/widget/feeds/status` 临时推送覆盖 |
| `neos_keymap` | whole screen, page pill | 键位速查（`tab=knobs\|macros\|layer`，`layer=auto\|0\|1\|2`，左屏幕旋钮 / 右音量旋钮），只读订阅电脑端旋钮映射与已同步的 VIA 键位摘要，支持预览控制栏与屏幕控制键切换标签 |
| `neos_network` | whole screen, page pill | 双向网速与最近 60 秒波形（`style=overlay\|split`，`unit=MB/s\|Mbps`），共用系统采样并防范计数器重置与休眠尖峰 |
| `neos_agent` | whole screen, page pill | AI 任务进度与套餐用量（`view=hybrid\|quota`，可选 `channel` 独立频道），通过 `neos75ctl feed push` 或 `PUT /api/widget/feeds/{channel}` 推送 |
| `neos_weather` | whole screen, page pill | 逐时天气（`city` 留空使用应用默认城市，`unit=c\|f`），定时拉取 Open-Meteo 实况与未来 6 小时温度曲线，断网自动回退带时间戳缓存 |
| `neos_calendar` | whole screen, page pill | 日程与月历（`view=agenda\|month`），优先读取本机系统日历并支持 ICS 订阅链接或本地 `.ics` 文件，显示当月圆点与下一场倒计时 |
| `neos_meeting` | whole screen, page pill | 会议状态（`view=both\|net\|audio`），同屏显示系统麦克风静音状态、输出音量、设备名与最近 60 秒双向网速波动 |
| `neos_lyrics` | whole screen, no pill | 随歌双语歌词（`align=center\|left`，`trans=0` 隐藏译文），连续播放时逐行上移，跳转进度时直接定位，支持本地 LRC、TTML 和联网查词，无词时保留曲目与封面 |
| `neos_typing` | whole screen, page pill | 打字节奏（`scale=100\|150\|200`），实时显示 WPM 速度表盘、今日峰值、敲击总数与连续输入时长；默认关闭，需在应用设置中手动开启 |
| `neos_radio` | whole screen | 网络收音机（`style=tuner\|vfd\|list`），支持国内与国际电台、M3U 导入、旋钮调台与可选的后台播放 |
| `neos_pip` | whole screen | 视频画中画投屏（`fit=cover\|contain`，`fps=12\|16\|20\|24`），手动开始后，仅前台采集画中画小窗、所选窗口或屏幕 |
| `neos_photo` | left strip or `full=1` | your picture (`src=`), like the stock custom-image page |

四个音乐页通过 `music.js` 复用当前封面。用 `?artwork=none` 预览缺图状态时，正在播放、Hi-Fi 播放器和磁带会收起封面，恢复原版布局。沉浸封面会显示一张没有贴标的黑胶唱片。

正在播放的黑胶露出约 42% 的直径，中心孔藏在封套内。封套和圆形唱片标签使用同一张图片。标签随播放转动，暂停时定格，继续播放时从原来的角度转动。

封面流居中显示当前专辑，订阅内置 `media_history` 数据源展示最近播放的最多四张不同历史封面（自动排除当前曲目，缺位用几何图案填充）。历史记录由服务端统一采集并持久化，支持跨页、切换唱机样式、播放器暂停清空及应用重启后保留；可在桌面端「插件 → 播放历史」或 `neos75ctl capability set|clear media_history` 调整保留时长或手动清空。脱离服务直接打开 HTML 时保留页面内离线回退。

## 通用渲染能力

普通 HTML 页面无需声明动画类型。服务根据画面变化和设备确认耗时决定何时加速、让后台预览稍等、按区域发送和静止后精修。下面的选项只用于表达渲染器无法从像素判断的需求。

| 场景 | 用法 |
| --- | --- |
| 首次加载要等异步初始化 | 在页面加载时将 Promise 赋给 `window.neos75Ready`。实时页、桌面预览和页面检查最多等 3 秒。后续更新可直接从 `window.render` 返回 Promise。 |
| 本地资源变化后自动刷新 | 自动跟踪 HTML、直接引用的本地脚本、外部样式表、图片、音视频和 `?src=` 文件。JS 动态资源及 CSS 间接引用可用 `data-watch="face.png,theme/colors.css"` 补充相对路径。 |
| 只让指定数据变化触发提前更新翻页预览 | `data-preview-fields="title,artwork_id"` 选择顶层字段。省略时沿用曲目信息和封面标识。时钟等不依赖曲目的页面可以写 `data-preview-fields=""`。避免选择每帧都变的时间、进度或频谱。 |
| 选择提前刷新预览的订阅 | `data-preview-feeds="weather,agent"` 使用页面订阅别名。省略时默认排除持续采样的 traffic 和 typing，空字符串关闭订阅触发的提前刷新。前台数据、权限和定期维护独立生效。 |
| 使用桌面标准裁剪器 | `data-media-editor="image"` 用于图片，`"media"` 也支持动图和视频。目录自动提供标准选项，页面可用 `neos75:options` 覆盖。编辑器使用原文件预览和另存 Page 5。 |
| 直接播放本地位图或动图 | `data-native-media="raster"` 使用固定的 320×320 侧栏或 480×360 全屏模板，支持裁剪、页码与播放速度。已支持的本地素材会绕过 HTML，其他来源回到 HTML。需要自定义叠加层时请省略此项和标准裁剪器。 |

这些 `data-*` 声明写在 HTML 文件的 `<body>` 开始标签上。[data.js](../widgets/data.js) 提供以下通用工具。

- `widgetFrameMs(64)` 返回本次前台帧经过的毫秒数，可省略上限。预览、进入页面和恢复首帧均返回 0。
- `widgetOption("speed")` 读取当前选项，缺失或留空时使用默认值。`widgetActions({press: "toggle"})` 合并页面动作和已交给页面的旋钮手势。
- `const clock = widgetTimeline()` 创建独立的前台计时器。设置 `clock.running`，每帧调用一次 `clock.advance(每秒增量)`，即可读取 `elapsedMs` 和 `position`。提词器按像素推进，节拍器按拍数推进。切页期间暂停，需要跨页继续的专注倒计时仍使用 `focus.timer@1`。
- 通过校验的内置页可声明 `data-optional="page.state@1"`，在初始化时调用一次 `const stats = widgetState({best: 0})`。前台渲染时修改对象中的数字、字符串或布尔字段，宿主会把变化合并到以页面文件名为名的状态空间中。不同选项共用一份记录，预览不会写入。可用 `neos75ctl state get neos_arcade --json` 查看街机最高分。自定义页使用上面的 `data-control` 方式。
- `const drawPath = widgetMemo(buildPath)` 只复用同步纯函数上一次成功计算的结果。把所有依赖作为参数传给 `drawPath`。对象按引用比较，内容变化时请替换对象。每帧仍可更新读数和处理输入。

离线二维码按需加载 [qrcode-generator](third_party/qrcode-generator/qrcode.js) 和 [qr.js](../widgets/qr.js)。`widgetQRCode(canvas, text)` 保留白边，默认每个模块至少占 3 像素。画不下时清空画布并返回 `false`，由页面提示用户缩短内容。

## 动态屏保

赛博鱼缸（`neos_aquarium`）和字符雨（`neos_rain`）的创意来自社区用户 coolmanman。两页共用 [Canvas 绘制代码](screensavers.js)，以 `DATA.frame.dt_ms` 推进动画，运行时无需网络。鱼缸可切换四种配色和时钟，字符雨有绿、蓝、琥珀三种配色。

在「屏幕页面 → 屏保与息屏」中使用时，两页临时覆盖当前画面，不占用旋钮位置。加入旋钮循环后，可在普通鱼缸页触发「投喂」（`screen:primary`）。

## 计时、灯牌与时区

- 专注计时由后台 `timer` 能力持久保存，默认处于「待开始」状态（不会切页即自动倒计时），在旋钮循环内切页或重启后自动续接并在后台按时唤醒；一旦从旋钮循环移出，页面即进入离线状态，后台计时会话、定时唤醒与联动状态灯牌会立即终止并重置，再次加回旋钮循环后重新以待开始状态启用。可通过桌面实时预览下方的动作栏、在「按键映射」绑定「屏幕控制」键（`屏确认` / `屏返回` / `屏−` / `屏+` / `屏↑`，或直接点击「填充 Fn 屏幕预设」一键填入空闲的 `Fn` 组合）、电脑端旋钮动作、或 `neos75ctl screen action` / `neos75ctl capability action timer ...` 控制开始、暂停、重置、调时与跳段；页面自身选项支持勾选「专注时联动状态灯牌」。
- 屏幕控制遵循统一的两段式映射：物理按键 / `Fn` 组合 / 旋钮手势先通过「按键映射」或「旋钮」映射到预留的 8 个屏幕控制槽位（`F16`–`F23`，`screen:primary`～`screen:right`），再由当前屏幕页面通过 `<meta name="neos75:actions">` 声明绑定；绝不借用普通打字键或系统媒体键。
- 灯牌可以直接在选项中设置，也支持通过预览控制栏、屏幕控制键或交给页面的旋钮手势切换档位；同时支持 `neos75ctl feed push status --mode meeting --sub "产品评审" --ttl 1800`（或 `PUT /api/widget/feeds/status`）临时覆盖显示，到期或清除后无缝恢复保存选项。灯牌只显示文字，不会控制系统勿扰或麦克风。
- 世界时钟按顺序读取逗号分隔的 IANA 时区，例如 `zones=北京=Asia/Shanghai,Asia/Tokyo,Europe/London,America/Los_Angeles`。名称可以省略。昼夜标记按当地 6 点和 18 点划分，时差以电脑所在时区为准。
- 键位速查只消费已发生的键盘读取与写入缓存及电脑端旋钮配置，不会在渲染期间额外轮询 VIA，也不暴露宏正文或程序路径；首次使用前打开桌面端「键盘」页同步一次即可看到宏、高级键和层键位。
- 「任务与额度」可用页面库的「复制 AI 提示词」接入，详见 [Skill 接入指南](../../.claude/skills/neos75-screen/references/agent-usage.md)。只看额度时选 `neos_agent?view=quota`。例如已用 60% 可推送 `neos75ctl feed push agent --source Codex --window "5 小时:60" --json`。任务和用量独立过期，`neos75ctl feed clear agent --part quota --json` 只清用量。
- 逐时天气、日程日历、同步歌词、播放历史与打字节奏均可在桌面端「插件」的对应详情页或 `neos75ctl capability list|set|refresh|clear|action` 中管理：天气不会按 IP 自动定位；日历优先读取本机系统日历（可选 ICS 订阅链接或本地 `.ics` 文件，链接仅保留在服务端）；播放历史默认开启（保留 7 天，可改 24 小时 / 30 天 / 永久或随时清空）；打字节奏统计默认关闭，开启后仅传递无参敲击脉冲，绝不记录键值或字符。
- Apple Music 播放时，Windows 通过系统媒体会话、macOS 通过「音乐」自动化或「系统媒体信息」获取曲目与进度。在「随歌」页按行显示歌词，逐字 TTML 会合并成行。可在「插件 → 同步歌词」指定文件夹，文件名可用 `歌手 - 歌名.ttml`、`歌名 - 歌手.lrc` 或 `歌名.lrc`，三种命名都支持两种扩展名。
- 本地文件优先。macOS 还会尝试只读匹配「音乐」已有的同步歌词缓存，缓存缺失或格式变化时会跳过。打开「允许联网查词」后，未匹配到本地歌词时会用歌名和歌手查询网易云音乐，Apple Music 曲目还可回退到 LRCLIB，查询时会附带可用的专辑和时长。关闭开关后仅使用本地来源。可用 `neos75ctl capability refresh lyrics --json` 重新匹配当前曲目。
- 自定义页面可声明 `<body data-feeds="custom:myfeed">` 接入外部脚本推送（`neos75ctl feed push custom:myfeed --json '{"temp":26}'`），或声明 `<meta name="neos75:actions">` + `data-feeds="state:my_app" data-control="state:my_app"` 零后端代码实现跨重启持久化与硬件按键交互，均无需额外授权。
