# neos75d HTTP API

`neos75d` (`python -m neos75screen.service`) is the single owner of the keyboard screen. It listens on
`127.0.0.1:47575` (`--port`), never on other interfaces, and writes `%APPDATA%\neos75screen\service.json`:

```json
{"port": 47575, "token": "…", "pid": 1234, "fake": false, "api": 1}
```

Management calls other than health use the service token: header `X-Neos75-Token: <token>` or `?token=<token>`
(for `<img>` and `EventSource`). The power, now-playing, capabilities, screen action, widget state, widget feed, plugin, companion management, radio and PiP endpoints require the header. The two companion v1 endpoints and the audio playback URL use separate, scoped credentials described below. Requests with a `Host` other than `127.0.0.1`/`localhost` are refused.
JSON in and out (UTF-8). Errors: `{"error": "...", "status": 400}` with that HTTP status (400 bad input,
401 token, 404 unknown route/widget/no frame, 409 needs the fake device or a running runner, 500).

桌面版使用 Electron 内置离屏渲染器（`render_backend: "electron"`）。独立服务可以通过
`NEOS75_RENDER_BRIDGE_URL` 和 `NEOS75_RENDER_BRIDGE_TOKEN` 指定回环地址及凭据。未注册或启动渲染时健康检查失败，
服务使用系统 Chromium（`render_backend: "cdp"`）。渲染凭据与服务 API 凭据独立。

The screen is opened only while the runner runs; `stop` releases it for other tools.

| method & path | body | returns |
|---|---|---|
| `GET /api/health` | | `{ok, api, pid, fake}` (no token) |
| `GET /api/status` | | `{api, render_backend, service, device, keyboard, runner, providers, pages, settings, paths}` (below) |
| `POST /api/media/now-playing` | `{title, artist, album, playing, pos, dur, rate?, artwork?, app, source}` | 上报当前曲目（可选 `artwork`: `data:image/...;base64,...` 封面），返回 `{ok}` |
| `DELETE /api/media/now-playing` | | 清除外部曲目，立即恢复原生媒体源，返回 `{ok}` |
| `GET /api/capabilities` | 需 `X-Neos75-Token` 请求头 | 列出所有已注册的内置数据源能力状态：`{v, capabilities: [{name, title, description, topic_prefix, enabled, opt_in, privacy_sensitive, in_cycle, state, active_keys, config, error, backend?, count?}], external_families: ["agent", "custom", "status"]}` |
| `PUT /api/capabilities/{name}` | 需 `X-Neos75-Token` 请求头；局部配置 JSON | 更新并持久化单项数据源配置到 `settings.capabilities`（`weather`: `{enabled, city}`；`calendar`: `{enabled, source: "auto"\|"system"\|"ics", ics_url, ics_path}`；`audio`: `{enabled}`；`lyrics`: `{enabled, lyrics_dir, online}`；`media_history`: `{enabled, max_items, ttl_hours}` 默认 `max_items=8`、`ttl_hours=168`（`0` 为永久）；`typing`: `{enabled}` 默认 `false`；`timer`: `{enabled, work, break, long, rounds, auto_advance, link_status}`；`state`: `{enabled}`），返回更新后的能力状态。未知能力返回 404，无效配置返回 400 |
| `POST /api/capabilities/{name}/refresh` | 需 `X-Neos75-Token` 请求头 | 立即触发对应数据源刷新并返回最新能力状态（未知能力返回 404） |
| `POST /api/capabilities/{name}/clear` | 需 `X-Neos75-Token` 请求头 | 清空对应数据源的历史或持久缓存并返回最新能力状态（如 `media_history` 清除历史与磁盘文件；未知能力返回 404） |
| `POST /api/capabilities/{name}/action` | 需 `X-Neos75-Token` 请求头；`{"action": str, "params"?: {...}}` | 调用有状态内置能力的标准动作（`FeedProvider.invoke()`），如 `timer` 支持 `toggle\|start\|pause\|reset\|skip\|inc\|dec\|configure`，`state` 支持 `set\|patch\|increment\|decrement\|toggle\|cycle\|start_countdown\|stop_countdown\|reset\|clear`（`params.namespace` 指定命名空间），返回执行结果与最新能力状态。未知能力返回 404，无效动作返回 400，对应页面未在旋钮循环中（离线状态）返回 409 |
| `GET /api/widget/state` | 需 `X-Neos75-Token` 请求头 | 列出所有已持久化的状态命名空间：`{"namespaces": [...]}` |
| `GET /api/widget/state/{ns}` | 需 `X-Neos75-Token` 请求头 | 读取持久状态命名空间 `state:{ns}`（`{namespace, exists, data, rules, updated_at}`；未初始化时 `exists` 为 `false`） |
| `PUT /api/widget/state/{ns}` | 需 `X-Neos75-Token` 请求头；`{"data": {...}, "rules"?: {...}}`（上限 16 KiB，嵌套 ≤ 6 层） | 整体写入并原子持久化 `state:{ns}`（活跃命名空间上限 32），可选声明后台定时规则 `rules.daily_reset`（每日零点清零字段列表）与 `rules.countdown`（`{end_at, on_expire}` 到点自动触发），立即推送订阅页 |
| `PATCH /api/widget/state/{ns}` | 需 `X-Neos75-Token` 请求头；局部对象 JSON（上限 16 KiB，嵌套 ≤ 6 层） | 浅合并更新 `state:{ns}.data`（并可选更新 `rules`），原子落盘并刷新订阅页 |
| `DELETE /api/widget/state/{ns}` | 需 `X-Neos75-Token` 请求头 | 删除并清空 `state:{ns}` 的持久状态与规则，通知订阅页 |
| `POST /api/screen/action` | 需 `X-Neos75-Token` 请求头；`{"action": str}` 或 `{"trigger": str}`（可选 `params`） | 向当前可见前台页面派发动作 ID 或屏幕控制槽位触发器（`screen:primary`～`screen:right`）：若页面声明 `data-control`（如 `timer`、`state:my_app`），直接路由到对应后台能力 `invoke()`；否则推入前台页面下一帧的 `DATA.frame.actions` |
| `PUT /api/screen/backlight` | 需 `X-Neos75-Token` 请求头；`{"percent": 0..100 \| null}` 或 `{"restore": true}` | V5 固件 RAM 级实时 PWM 背光（0% 息屏至 100% 满亮，`null` / `restore: true` 恢复原厂亮度），全程零 Flash 擦写，切回原厂页、退出实时或超时自动还原；返回 `{ok, percent, override}` |
| `POST /api/screen/verify` | `{session_id}` | 快速验证正在显示的自定义页面，返回 `device.verification`。只接受请求头鉴权。连接变化、刷写保护期、当前传输异常或停留在原厂页面时返回 409。 |
| `GET /api/screen/diag` | | V5 固件只读硬件诊断快照：`{direct_fb, backlight_override, backlight_percent, stock_backlight_percent, overflow_count, dma2d_ops, flips, lcd_l0_addr, front_addr, ring_peak, tx_peak}` |
| `GET /api/widget/feeds` | 需 `X-Neos75-Token` 请求头 | 列出系统、内置能力与外部推送频道元数据（`{v, topics: {name: {channel, kind, v, rev, state, has_task?, has_quota?, updated_at, expires_at?}}}`），不含私密正文 |
| `PUT /api/widget/feeds/{channel}` | 需 `X-Neos75-Token` 请求头；允许 `agent[:名称]`、`custom:<名称>`、`status[:名称]`，正文上限 16 KiB，嵌套上限 6 层 | 写入外部数据频道（活跃外部频道总上限 32）：① `agent[:名称]` 推送任务（`source`, `project`, `state`: `running\|waiting\|done\|error\|idle`, `title`, `progress`, `ttl`/`task_ttl`）与/或套餐用量（`windows`: `[{label, used, reset?}]`, `quota_ttl`），`replace: true` 整频道替换；② `custom:<名称>` 通用 JSON 推送，接受 `{"data": <JSON值>, "ttl"?: 5..86400, "state"?: "ready"\|"stale"}` 或直接传入 JSON 对象（可选 `ttl`，省略时常驻内存直至清除或重启）；③ `status[:名称]` 状态灯牌临时覆盖（`{"mode": "onair"\|"meeting"\|"focus"\|"away", "sub"?: str≤80, "ttl"?: 5..86400}`，默认 TTL 3600 秒）。系统保留主题返回 403，频控超限返回 429，超上限返回 409 |
| `DELETE /api/widget/feeds/{channel}` | 需 `X-Neos75-Token` 请求头；`agent*` 可选 `?part=task\|quota` | 立即清除外部频道（或仅清除 `agent` 的任务 / 用量），递增 `rev` 并同步刷新订阅页与屏幕缓存 |
| `GET /api/media/system` | | macOS 系统媒体信息（可选，读取所有播放器）：`{supported, available, installed, healthy, version, installed_at, checked_at, path}` |
| `POST /api/media/system` | `{source?}` | 把内置适配器装到用户数据目录并自检，返回同一状态；缺少组件或系统拒绝时 409 |
| `DELETE /api/media/system` | | 卸载系统媒体信息，媒体源回退 Apple Music / Spotify，返回同一状态 |
| `POST /api/render/bridge` | `{url, token, capabilities?}` | 注册桌面离屏渲染器，返回 `{ok}` |
| `DELETE /api/render/bridge` | | 注销离屏渲染器，切回 CDP，返回 `{ok}` |
| `GET /api/widgets` | | library `[{name, title, description, credits, group, category, category_label, options, variants, actions, control?, fps, adaptive, max_fps?, feeds?, status_bar, quality, path, mtime}]`（`category`: `music\|clock\|system\|focus\|media\|custom`；`credits`: `[{label?, text, url?}]`，来自 `<meta name="neos75:credits">` / `neos75:credit`，仅保留安全 `https://` 链接） |
| `GET /api/pages` | | selection: `[{entry, name, options, label, position, title, known, variant_label}]` |
| `PUT /api/pages` | `{pages: [entry, ...]}` | new selection (1..8 entries, validated, saved atomically) |
| `POST /api/pages/add` | `{entry, position?}` | new selection (`position` 0-based, default end) |
| `POST /api/pages/remove` | `{index}` | new selection |
| `POST /api/pages/move` | `{from, to}` | new selection (`to` is the index after removal) |
| `POST /api/pages/replace` | `{index, entry}` | new selection (e.g. changed options) |
| `GET /api/preview?entry=&label=&width=&fresh=1` | | PNG of the entry with sample data (cached on disk) |
| `GET /api/screen.jpg` | | the frame the screen shows now (as rendered) |
| `POST /api/screen/page5` (alias `/api/screen/gif`) | `{path, fit?, quality?, max_frames?, speed?, max_fps?, start_s?, max_duration_s?}` | persistently save an image, animated image (GIF/WebP/APNG/TIFF), SVG or short video (MP4/WebM/MOV/...) onto stock Page 5 in external flash (`B0` static or `FC` 2–256 frame `UB` animation). Stops and resumes the live runner automatically; returns `{ok, mode, kind, frames, width, height, duration_ms, quality, bytes, space, clipped, extractor}` |
| `POST /api/system/power` | `{"event":"suspend"}` 或 `{"event":"resume"}`，使用 `X-Neos75-Token` | `{ok, event, action}`，action 为 `stopped`、`started` 或 `ignored` |
| `POST /api/runner/start` · `/stop` · `/restart` | | `{ok, runner}` |
| `GET /api/settings` · `PUT /api/settings` | changes | `{run_on_start, interval, quality, transfer_mode, skip_stock_pages, wired_sleep_enabled, extra_dirs, feed_grants, capabilities, automation}`。传输偏好 `transfer_mode` 可选 `auto`（默认）、`concurrent`、`serial`、`standard`（常规 HID）。变更时重启正在运行的画面传输，实际通道见 `device.dual_hid`。 |
| `GET /api/log` | | `[{time, message}]` (last 300) |
| `GET /api/events` | | server-sent events, see below |
| `GET /api/keyboard/via` | | the keyboard itself over VIA (not the screen): `connection` (wired / 2.4g), `protocol`, `layers`, `rows`, `cols`, `keymap[layer][row][col]`, `encoders[layer][encoder]` = `{cw, ccw, press}` (encoder 0 volume knob, 1 screen knob), `lighting`, `system` (item → value), `battery` `{percent, charging}`, `names` (code → label/name), `layout` (key rectangles with matrix positions, from the official definition; null without it), `macros` (16 action lists, see PUT below), `macro_space` `{count, size, used}`, `tap_dances` (`[{index, tap, hold, double_tap, tap_hold, term}]`), `labels` `{macros, tap_dances}` (index → name), `backup`, `backup_time`, `simulated` (the `--fake` keyboard). `macros`/`tap_dances` are null when the keyboard does not answer them. 409 when no keyboard is connected. The first read saves `keyboard_backup.json` |
| `GET /api/keyboard/via/catalog` | | keycode groups for a picker, lighting effects, system items and options, knobs |
| `PUT /api/keyboard/via/key` | `{layer, row, col, keycode}` | write a key into the keyboard (reboot/erase keycodes are refused, 400) |
| `PUT /api/keyboard/via/swap` | `{layer, first, second}`，两个键位各为 `{row, col, code}` | 交换同层两个键位。先核对当前键码，逐键写入并回读，失败时尝试还原。成功返回 `{ok: true}` |
| `GET /api/keyboard/via/knob-enhance` | 可选 `?live=1` | 默认仅读取本地事务。返回 `active`、`status`（inactive / pending / active / conflict）、`layer`、`include_press`、`created_at`、`via_keys`、`simulated` 和 `slots`。每项含 `slot`、`label`、`original`、`sentinel` 及其 `_desc`。实时查询另外返回 `current`、`current_desc`、`matches_sentinel`、`conflict` |
| `POST /api/keyboard/via/knob-enhance/enable` | `{"layer":0,"include_press":false}`（均可省略） | 真机启用需要 macOS 和 Neos75Helper。先备份并检查所有层的矩阵和编码器，从 F13 至 F20 依次选择未被其他位置占用的键码，分配给指定层的音量旋钮顺、逆时针及可选按压。可用键不足时返回占用位置。逐槽回读，失败即尝试回滚。重复启用会核对现值，同层切换按压选项只改按压槽。换层前需还原 |
| `POST /api/keyboard/via/knob-enhance/restore` | `{"force":false}`（默认） | 核对设备序列号，缺少序列号时参考其余键位指纹及增强槽位现值。设备不匹配时保留事务。恢复保存的原值，返回状态及 `conflicts` 槽名列表。保留手动修改和对应事务记录，`force:true` 才覆盖冲突。全部还原后清除事务。断电或回读失败留下的 pending 事务可重试还原 |
| `GET /api/keyboard/via/screen-preset` | | 查询可逆 Fn 层屏幕控制预设状态（8 个空闲/重复 Fn 组合 → `F16`–`F23`：`Fn+圆键`、`Fn+屏幕旋钮按/逆/顺`、`Fn+Home/End/,/.`），返回 `status`（`inactive`/`partial`/`active`）、`applied_count`、`available_count`、`custom_count`、`can_restore` 与 `slots` |
| `POST /api/keyboard/via/screen-preset/apply` | `{"force":false}`（默认） | 先自动备份，再把 8 个屏幕控制槽位（`F16`–`F23`）写入空闲的 Fn 层组合；默认跳过已被用户手动自定义的槽位（`skipped`），写入前记录原值到 `screen_preset_tx.json` 以便一键还原 |
| `POST /api/keyboard/via/screen-preset/restore` | `{"force":false}`（默认） | 安全还原由屏幕控制预设写入的 Fn 层键位；保留之后被用户手动修改过的槽位（`conflicts`），`force:true` 时强制覆盖 |
| `PUT /api/keyboard/via/knob` | `{layer, encoder, gesture: cw/ccw/press, keycode}` | write a knob turn or press into the keyboard |
| `PUT /api/keyboard/via/lighting` | `{brightness?, effect?, speed?, hue?, saturation?}` | lighting, saved in the keyboard |
| `PUT /api/keyboard/via/system` | `{item, value}` | a system setting (see catalog) |
| `PUT /api/keyboard/via/macros` | `{macros: [[action…] ×≤16]}` | write all macros (whole buffer; actions `{type: tap/down/up, code ≤ 0xFF}`, `{type: delay, ms}`, `{type: text, text}` ASCII) → `{macros, macro_space}` |
| `PUT /api/keyboard/via/tapdance` | `{index, tap, hold, double_tap, tap_hold, term}` | write an advanced key (Vial tap dance; keycode 0x5700 + index) → the entry read back, plus `names` |
| `PUT /api/keyboard/via/label` | `{kind: macros/tap_dances, index, name}` | our own name for a macro or advanced key (kept on this PC, `keyboard_names.json`); empty name removes it |
| `POST /api/keyboard/via/restore` | | write the backup back (keys, knobs, lighting, settings, macros, advanced keys) |
| `GET /api/keyboard/via/battery` | | `{battery: {percent, charging} \| null}` from the keyboard |
| `GET /api/knobs` | | what the two knobs do: `config` (`enabled`, optional `suppress_media`, `screen`/`volume` → gesture → `{action, keys?, target?}`), `catalog` (knobs, gestures, actions, what `default` does), `status` (`hook`, `hook_error`, `hook_error_code`, `capabilities`, `via_enhanced`, `via_enhanced_keys`, `suppress_media`, `takeover`, `firmware_takeover`, `connected`, `held`) |
| `PUT /api/knobs` | `{config}` | change it (validated, 400 for an unknown action or key; saved in `knobs.json`; applies at once) |
| `POST /api/permissions/refresh` | `{pane?}` | 权限变更后热恢复失败的本机旋钮监听 / 快捷键发送（`accessibility` / `input_monitoring`）或因 `permission_denied` 停止的系统音频频谱采集（`audio_capture`）；返回 `{ok, retried, knobs, providers}` |
| `POST /api/knob` | `{direction: -1/0/1}` | 屏幕旋钮翻一页。真机通常需要 `device.capabilities.test_knob`，跳过原厂页时由服务直接翻页。仅模拟设备支持按下（0）。 |
| `POST /api/fake/keyboard` | `{battery, charging, link}` | fake device only |
| `POST /api/shutdown` | | stops the runner (releases the device) and the service |

`settings.wired_sleep_enabled` 默认为 `false`。开启后，桌面端在有线连接时按键盘的「休眠时间」（VIA item 7）
关闭键盘灯，按键或操作旋钮即可唤醒。鼠标、锁屏和媒体播放不影响计时。支持实时背光的自定义页面会同时息屏。
无线休眠仍由键盘固件执行。**有线暂不支持感应唤醒**，感应开关（item 9）只对无线生效。
macOS 需授予输入监控权限。活动感知中断时，服务会尝试恢复灯光并暂停计时。待恢复的亮度记录保存在
`wired_sleep_recovery.json`，即使功能已关闭，服务也会在键盘重连后核对设备并重试。详见 `status.wired_sleep` 与 `wired_sleep` 事件。

`settings.skip_stock_pages` 默认为 `false`。可用 `neos75ctl settings skip_stock_pages=true --json` 开启，修改时会重启正在运行的实时显示。
固件支持 `device.capabilities.knob_takeover` 时，`runner.skip_stock_pages` 为真表示服务正在接管翻页，所有已选页面共用一个实时槽位（`runner.paged=false`），不使用固件的分页面预览缓存。
跳过原厂页时，已选页面从 Page 1 开始编号，默认翻页和映射的上一页、下一页均在已选列表内循环。其他旋钮动作保持原设置。固件不支持接管时保留偏好，沿用原厂循环和从 Page 7 开始的编号。

`GET /api/knobs` 的 `status.capabilities` 返回平台标识 `platform` 和布尔值。
`screen_turn` 表示可使用固件接管，当前设备是否支持见 `firmware_takeover`。
`screen_press`、`volume_turns`、`volume_press` 表示有对应的输入后端，`post_shortcut` 表示有快捷键发送后端。
`helper_ready` 表示 macOS helper 已安装或 Windows 内置后端可用。
`suppress_media` 表示支持媒体拦截，`via_enhanced` 表示已启用 VIA 增强。
能力查询不触发权限提示。运行时错误见 `hook_error_code` 和 `hook_error`，固件上报的屏幕旋钮转动可独立工作。

macOS 默认以非独占方式读取设备，原厂按键仍会到达系统。
VIA 增强模式在所选层改用专用 F 键，监听需要输入监控，拦截和快捷键发送还需要辅助功能。
可在旋钮配置中显式设置 `suppress_media: true` 开启实验性媒体键拦截。
`status.via_enhanced` 提供离线事务详情，`via_enhanced_keys` 列出当前专用键。

休眠会停止显示并等待屏幕句柄释放。唤醒会为休眠前启用的显示创建新会话，从全帧开始。
手动停止会取消待恢复的显示。重复电源通知幂等。刷写期间忽略休眠，存在 `flashing.lock` 时唤醒跳过启动；
锁移除且 1.5 秒去重窗口结束后，新唤醒通知可以重试。真机恢复复用设备重连流程，等待约 20 秒的开机静默期后重新握手。

Entries: a widget name plus options as a query string, `neos_photo?src=D:/a.jpg&full=1` (spaces as `%20`).
页面列表返回的 `position` 和 `label` 对应当前显示页码，`neos75ctl pages` 也按此编号操作。API 的 `index`、添加位置和移动位置始终从 0 开始。

页面可在 `neos75:options` 中分别声明独立开关，再用 `neos75:variants` 指定组合预设。
选项的 `aliases` 可将旧值映射为一组选项。已保存的 `entry` 保持原样，`options` 和 `variant_label` 反映展开后的设置。
显式指定的其他选项优先于旧值映射。

`GET /api/widgets` 返回起始帧率 `fps`，布尔值 `adaptive` 表示是否自动调节帧率。HTML 页面默认从 12 fps 开始，
根据实测的渲染耗时和传输确认耗时自动调节。软件按固件的 15 ms 重绘周期限速，LCD 实际刷新率未经测量。
页面可用 `data-fps` 和 `data-max-fps` 分别指定初值和上限，两者相同即可固定目标帧率。
仅当 `adaptive` 为真且页面设置的上限低于软件上限时，响应才包含 `max_fps`。

`media_editor` 为 `image`、`media` 或空字符串，表示是否使用桌面标准裁剪器。
`native_media` 为 `raster` 或空字符串，表示是否允许标准位图模板直接播放本地素材。
两项分别读取页面的静态声明。仅提供文件选项的页面仍通过 HTML 预览，以保留叠加内容。
详见[通用渲染能力](../../../../design/neos/README.md#通用渲染能力)。

前台页面仅在 `DATA.frame?.active` 为真时按 `dt_ms` 推进动画，首帧和恢复首帧的间隔为 0。
切出页面时，服务保留键盘最后确认的完整画面作为翻页预览，包含已完成的局部更新。
服务优先发送新页首帧，再上传离页快照。停留在原厂页期间会推迟上传。
切歌、封面变化或页面修改会使相关快照失效。需要后台渲染预览时 `active` 为假，预览或选项重绘时 `DATA.frame` 可为 `null`。
只有声明 `<body data-knob-input>` 且用户将手势映射为 `page_input`（交给当前页面）时，
`DATA.frame.inputs` 才会收到对应的 `{knob, gesture}` 事件。页面不会自动改绑旋钮，请保留翻页手势。

交互页面还可通过 `<meta name="neos75:actions" content='[...]'>` 声明可触发动作（接受 `[{"id", "label", "triggers"?: [...]}]` 列表，或简写字典 `{"primary": "开始 / 暂停", ...}`，每个页面最多 16 个动作、每动作最多 8 个触发器）：
- 桌面端实时预览下方会自动渲染对应的紧凑动作按钮，点击调用 `POST /api/screen/action`。
- 8 个预留的「屏幕控制」动作槽位（`screen:primary` / `secondary` / `prev` / `next` / `up` / `down` / `left` / `right`，对应 VIA 键码 `F16`–`F23` / `0x6B`–`0x72` 与电脑端旋钮动作 `screen_primary`–`screen_right`）由用户在「按键映射」或「旋钮」中自由绑定（亦可在「按键映射」一键填充空闲的 `Fn` 层预设组合）；服务仅在当前可见前台页面声明了对应槽位时按设备过滤拦截 `F16`–`F23`，绝不借用或拦截普通打字键与媒体键。
- 若页面同时声明 `<body data-control="timer">` 或 `<body data-control="state:<ns>">`，匹配到的动作会直接由服务端路由至对应有状态后台能力（`FeedProvider.invoke()`），在旋钮循环内切页或重启不丢状态、后台定时自动唤醒；未声明 `data-control` 时，动作事件以 `[{action, trigger, ...}]` 推入前台页面下一帧的 `DATA.frame.actions`。
- **旋钮循环作用域与离线隔离**。服务以旋钮循环和实际显示的临时页为准，移除页面后关闭对应的离屏标签页。共享数据源在最后一个页面或独立指令不再使用时停采。仅监听状态不能维持电台播放、投屏或专注计时。离线后终止 `timer` 会话、释放联动灯牌、取消对应 `state:<ns>` 的倒计时和定时唤醒，停止播放历史记录和后台采集。离线控制动作返回 409。

页面可通过 `<body data-feeds="...">` 按需订阅系统、内置能力与外部推送主题：支持 `traffic`、`keymap`、`audio`、`lyrics`、`media_history`、`typing`、`calendar`、`weather` / `weather:{city}`、`timer`、`state:<名称>` / `state:{channel}`、`status` / `status:{channel}`、`agent` / `agent:{channel}`、`custom:<名称>` / `custom:{channel}`（`state:foo` / `custom:foo` 分别对应别名 `DATA.feeds["state:foo"]` / `DATA.feeds["custom:foo"]`，带选项占位符的主题映射到前缀别名）。
每个主题在 `DATA.feeds[alias]` 中以 `{v, rev, state, value, updated_at?, expires_at?}` 下发（`state` 可为 `ready` / `stale` / `empty` / `disabled` / `permission_required` / `error` / `unauthorized`，`widgetFeed(alias)` 读取 `ready` 值；其中 `media_history` 的 `value` 为 `{items: [{key, title, artist, album, app, cover_id, source_artwork_id, artwork_id, artwork, artwork_color, played_at}, ...]}`，按最近播放倒序排列。`cover_id` 供封面流在当前历史内识别同图的不同分辨率，`source_artwork_id` 表示播放器传入的图片，`artwork_id` 对应历史选用的清晰版本。同一张封面的不同歌曲分条保留；`timer` 的 `value` 为 `{state, stage_index, phase, phase_label, round, rounds, total_ms, remaining_ms, end_at_ms, work, break, long, auto_advance, completed_rounds}`；`state:<ns>` 的 `value` 为 `{data, rules}`）。
服务端按标签页追踪 `rev`，仅在版本变化、清空、过期或频道切换时增量下发，并在 `data.js` 内按主题合并（`null` 表示删除，`feeds_reset: true` 表示整表重置）。
未声明 `data-feeds` 的旧页面完全不接收 `feeds` 字段。权限按解析后的真实文件路径判断：内置页面自动授权全部内置主题；
自定义页面默认可订阅 `traffic`、`weather` / `weather:*`、`timer`、`state:*`、`status` / `status:*`、`custom:*`；如需订阅敏感主题（`keymap`、`calendar`、`audio`、`lyrics`、`media_history`、`typing`、`agent*`）需在 `settings.feed_grants` 中按 `custom:<页名>` 或绝对路径显式授权。
变更配置、开关、清空或撤回授权会立即推送最新状态并使页面缓存与预览缓存失效；隐私敏感主题（如 `calendar`、`media_history`、`typing`）的实时数据绝不写入磁盘预览缓存。

外部播放器或浏览器扩展应在切歌、暂停、拖动进度时上报，并在活跃期间至少每 15 秒内刷新一次。
`title`、`artist` 至少提供一个，其余字段可省略。`pos` 和 `dur` 为非负秒数，时长未知时使用 0；`rate` 为可选播放倍速（默认 1）。
`playing` 为布尔值，默认暂停。播放时服务按单调时钟与倍速推进进度。上报仅保存在内存里，
15 秒到期或主动删除后，小组件恢复显示 Windows SMTC 或 macOS Apple Music / Spotify 的最新状态。
macOS 服务凭据位于 `~/Library/Application Support/neos75screen/service.json`。

## 快捷指令

`GET /api/plugins` 返回宿主输入 `inputs` 和插件信号 `contracts[].providers[].signals`。`PUT /api/settings` 的 `automation` 支持部分更新。总开关 `enabled` 默认关闭，`cooldown` 为旋钮操作后的暂停秒数（0–600，默认 60）。`shortcuts` 整体替换列表，支持 32 条自建指令和一条内置指令。旧配置文件在加载时转换，写入 API 不再接受 `standby` 或 `automation.rules`。

```json
{
  "automation": {
    "enabled": true,
    "shortcuts": [
      {
        "name": "构建通知",
        "trigger": {"contract":"desktop.notification@1","field":"event","op":"event","value":"build"},
        "steps": [{"action":"banner","target":"{text}","seconds":5}]
      },
      {
        "builtin": "standby",
        "name": "屏保与息屏",
        "enabled": true,
        "trigger": {"contract":"desktop.session@1","field":"idle_quiet","op":"gte","value":"300"},
        "steps": [
          {"action":"saver","target":"neos_aquarium?water=blue&clock=1"},
          {"action":"wait","seconds":600},
          {"action":"off"}
        ]
      }
    ]
  }
}
```

指令包含 `name`（可选，最多 48 字符）、`enabled`（默认开启）、一个 `trigger` 和 1–16 个有序 `steps`。内置指令的 `builtin: "standby"` 仅标记不可删除。省略时服务保留已有条目，重复提交会报错。自建指令可以使用相同的触发条件与操作。

| 触发字段 | 约定 |
| --- | --- |
| `contract`、`source`、`field` | 能力 ID、提供方 ID（默认 `builtin`，插件填 `插件ID/服务ID`）、已声明的字段。提供方停用时暂停，不自动换源 |
| `op`、`value` | `eq` 相等、`in` 逗号分隔候选、`gte` / `lte` 数值比较、`soon` 日程开始前分钟数、`event` 新事件。比较值为字符串 |
| `enter`、`exit` | 持续满足和退出延迟，0–600 秒。电脑状态默认均为 0，其他状态默认 2 和 5。事件直接触发 |

`desktop.session@1` 的 `locked`、`display_off`、`inactive` 分别表示电脑锁定、显示器熄灭、任一发生。两者重叠时 `inactive` 不重新计时。`idle` 为无操作秒数，`idle_quiet` 在播放媒体时暂缓，播放结束后重新计时。已自动息屏时播放媒体不会唤醒小屏。

| 操作 `action` | 参数及效果 |
| --- | --- |
| `page` / `saver` | `target` 为页面库条目，可带选项。临时切页或显示屏保，不占旋钮槽位 |
| `off` / `hold` | 关闭背光或阻止空闲触发的显示操作 |
| `banner` | `target` 为 1–100 字符的提醒，事件正文用 `{text}` 引用 |
| `status` | `target` 为 `onair`、`meeting`、`focus` 或 `away`，仅供已授权的状态订阅读取，已有推送优先 |
| `wait` | `seconds` 为 1–3600 的整数，延后后续操作，不能放在末尾 |

相邻操作同时生效。切页、屏保、息屏共用一个显示位置，同类输出之间须插入等待，后一个替换前一个。事件触发的操作与顶部提醒可分别指定持续时间 `seconds`（1–60，默认 5）。新事件从头开始，持续条件退出后取消后续操作。各输出按指令顺序选取，空闲显示让位给其他显示操作或保持亮屏。旋钮冷却不阻止电脑状态和顶部提醒。

锁定时屏蔽个人页面、通知和状态，仅允许本地内置鱼缸、字符雨和黑屏。鱼缸支持 `water=coral|blue|jade|amber` 和 `clock=1|0`，字符雨支持 `ink=green|ice|amber`。手动调暗到零和原厂页优先。

`POST /api/notify` 必须使用服务令牌请求头。提交 `{"source":"build","text":"构建完成"}`，来源默认 `local`，最长 48 字符，单行正文最长 100 字符。只有匹配通知指令的运行会话才接受。`accepted` 表示收到输入，实际画面仍受优先级、息屏和锁定保护约束。`value` 可按来源过滤，`*` 接受任意来源。提醒中可用 `{text}` 显示原文。通知只在内存中短暂保留，同一渲染周期只取最新一条，不提供可靠消息队列。插件子进程请通过自身声明的字段发送事件，无需服务令牌。

`GET /api/status` 的 `runner.standby.state` 取值为 `disabled`、`active`、`aquarium`、`rain`、`saver`（页面屏保）、`focus`（临时页面）、`off`（自动息屏）、`manual`（手动息屏）或 `mask`（隐藏个人画面）。`locked` 为最近确认的锁定状态，`errors` 可包含 `session`、`display`、`brightness`、`render`。无运行实例时仅返回 `{"state":"disabled"}`。

## Status

`providers.audio` 包含 `backend`、`state`、`error`、`signal_active`。频谱页面可见时启动采集。
`providers.media` 包含当前 `source`、`state` 及独立的 `native_state`（如 `not_running` 或 `permission_denied`）。
`providers.mac_helper_ready` 表示能找到可执行 helper，其他平台为 null。读取状态仅使用缓存和文件检查。

```json
{
  "service":  {"pid": 1, "port": 47575, "fake": false, "uptime": 12, "clients": 1},
  "device":   {"state": "idle|connecting|connected|absent|error", "error": null, "error_code": null, "fake": false,
               "model": "ZG06_2.31_V2.0", "build": "V1.0.3 Nov 11 2026 00:21:02",
               "page5": {"width": 480, "height": 360, "image_space": 520192, "gif_space": 13836288},
               "backlight": {"percent": 80, "override": false, "stock_percent": 80},
                 "dual_hid": {"active": true, "frames": 12, "error": null},
                 "capabilities": {"proto_version": 2, "host_pages": true, "dual_hid": true, ...}},
  "keyboard": {"reported": true, "live": true, "battery": 76, "charging": false, "link": 4, "connection": "2.4g"},
  "wired_sleep": {"enabled": false, "state": "disabled|armed|sleeping|degraded", "connection": "wired",
                  "minutes": 5, "idle_seconds": 12, "remaining_seconds": 288, "sensing_ok": true,
                  "keyboard_dark": false, "screen_dark": false, "reason": null,
                  "proximity_wake": "unsupported_wired", "proximity_note": "有线下感应唤醒暂不支持，按键 / 旋钮 / 按钮唤醒"},
  "runner":   {"state": "stopped|starting|running|waiting|stopping|error", "error": null, "error_code": null, "fps": 1.0,
               "frames": 31, "regions": 0, "paged": true, "page_index": 1, "page": "neos_system",
               "label": "Page 8", "visible": true, "since": 1762560000.0},
  "pages": [...], "settings": {...},
  "paths": {"root": "...", "custom_dir": "...", "data_dir": "..."}
}
```

`runner.fps`: screen updates per second (full or region frames) over the last 3 s. `visible` false: the
knob is on a stock page (nothing is sent then).

`device.capabilities.dual_hid` 表示固件支持双通道图像。
连接期间可通过 `device.dual_hid.active` 查看 SDK 当前是否可用双通道。
`active` 和 `serialized` 均为 `true` 时使用双通道兼容模式。主机先发完高速 Feature 报告，再发一个中断 OUT 尾包。只在 `active` 为 `true` 时解读 `serialized`。
V6 在 macOS 上默认使用兼容模式。Windows 并发失败后，能确认前一笔已结束时用兼容模式重试一次，掉线时在重连后使用兼容模式。
`frames` 是当前连接中双通道成功完成的图像传输数，包含页缓存写入。
使用普通 BA 的小帧不增加该计数。传输失败后切回 BA 时，`error` 会记录触发自动回退的原因。
若因之前的双通道故障在重连时选择常规 HID，`active` 为 `false`，本次连接的 `error` 为 `null`。固件能力位保持不变。

## Events (`GET /api/events`)

`data: {json}` lines; the first event is `{"type": "status", ...status}`. Then:

| type | fields |
|---|---|
| `page` | `index`, `count`, `label`: the knob moved to another of our pages |
| `visibility` | `visible`, `reason`: our slot shown / the knob left for a stock page |
| `knob` | `direction` (1, -1, 0 = press), `knob`, `taken` (the firmware took the turn over: no page moved) |
| `button` | `button`, `action` (`press`/`hold`), `action_code`, `raw_code`, `taken`：V5 固件硬件按键 / 长按事件（`0x23`） |
| `backlight` | `percent`, `override`：V5 实时 PWM 背光变更或恢复原厂亮度 |
| `knob_action` | `knob`, `gesture` (cw, ccw, press, hold_cw, hold_ccw), `action`: a mapped knob action ran |
| `screen_action` | `action`, `trigger`, `control`: 前台交互页通过屏幕控制键、旋钮手势或 `POST /api/screen/action` 触发了动作 |
| `knobs` | `config`: the knob actions changed; VIA enable/restore also includes `via_enhanced` |
| `keyboard` | as `status.keyboard` |
| `frame` | `frame_version` after each successful screen update. Fetch the latest `/api/screen.jpg` once if several events arrive during a fetch. |
| `display_trace` | `session_id`, `event` (`first_frame` / `transfer_error`)。首次收到画面回执或出现传输错误时通知客户端刷新连接状态。 |
| `display_verification` | 与 `device.verification` 相同。等待新前台画面回执 `waiting`（最多 3 秒），收到后在原会话中后台观察 `observing`（10 秒），最后为 `verified` 或 `failed`。重复请求不会重置计时。刷写后的完整验收仍由刷写工具执行。 |
| `tick` | `fps`, `frames`, `page_index`, `visible`, `frame_version` (sent when one changes, ≤ 1/s) |
| `selection` | `pages` (also when the selection file was edited by someone else) |
| `runner`, `device` | `state`, `error`, `error_code` (`STOCK_FIRMWARE`, `DEVICE_ABSENT`, `DEVICE_LOST`, `SCREEN_DRIVER_MISMATCH`, `SCREEN_BOOTING`, `BROWSER_MISSING`, `BROWSER_FAILED`, `SCREEN_TIMEOUT`, `SCREEN_PROTOCOL`, `PAGE_CONFIG`, `UNKNOWN`) (+ `info` for device) |
| `settings` | `settings` |
| `standby` | 同 `runner.standby`，触发状态、锁定或错误变化时推送 |
| `wired_sleep` | 同 `status.wired_sleep`，有线休眠状态、降级原因或剩余时间变化时推送 |
| `capability` | `name`, `capability`：内置数据源能力配置变更或清空时推送最新状态对象 |
| `feed` | `channel`, `rev`, `state`：非高频数据频道变更、过期或清除（仅元数据，不含任务内容） |
| `media_upload` | `state` (`preparing`/`uploading`/`done`/`error`), `percent`, `sent?`, `total?`, `message`, `result?`, `error?` |
| `radio` | 后台网络收音机状态（`playing`, `muted`, `volume`, `station`, `status`, `command_seq`, `tune_seq`） |
| `pip` | 画中画控制状态（`armed`, `visible`, `want_capture`, `capture_id`, `mode`, `fit`, `fps`） |
| `companions` | 外部配对或在线状态改变，重新读取 `GET /api/companions` |
| `plugins`、`plugin-library` | 后台状态或插件清单变化，重新读取 `GET /api/plugins`。清单变化也需刷新页面库 |
| `log` | `message` |

A `: ping` comment every 15 s keeps idle connections open.

## 页面插件与配套服务

管理接口使用主服务令牌请求头。清单、授权边界与同步协议见[页面插件指南](../../../../docs/PAGE_PLUGINS.md)。

| 请求 | 用法 |
|---|---|
| `GET /api/plugins` | 返回两处安装的 `plugins` 清单、运行状态、页面依赖和 `contracts` 能力目录。`bundled` 表示随应用安装，`verified` 表示与应用审核摘要匹配，`folder` 为实际安装目录 |
| `GET /api/plugins/<id>/dependencies` | 查询每页的依赖、缺失项、来源和反向使用关系 |
| `GET /api/plugins/<id>/logs` | 本次会话的生命周期事件和脱敏异常位置 |
| `PUT /api/plugins/sources` | 经用户确认后发送 `{"consumer":"dial_main","capability":"clock.local@1","source":"clocksource/clock"}`，来源空串恢复默认。系统页面默认继承 `consumer=builtin` 的来源，也可按页面单独指定 |
| `POST /api/plugins/<id>/review` | 复查安装内容和摘要，不执行代码 |
| `POST /api/plugins/<id>/start`、`restart`、`stop`、`revoke` | 控制已授权子进程，桌面端独立确认执行授权。单服务内置插件支持按需启停，多服务内置插件请用 `PUT /api/capabilities/<topic>` 单独设置 `enabled`。宿主通道不创建进程。普通 API 令牌不能授予新权限 |
| `POST /api/plugins/inspect` | 发送 `{"folder":"绝对路径"}`，检查文件，返回清单和 `digest` |
| `POST /api/plugins/install` | 发送同一 `folder` 和经确认的 `digest`，复制清单声明的文件 |
| `DELETE /api/plugins/<id>` | 撤销授权并移除自行安装的副本，循环中的页面需先移出 |

内置插件的 `host.capabilities` 逐项列出启用状态。原单服务 ID 的启停请求只影响对应能力，例如 `screen-lyrics/stop` 只停用歌词。页面库独立页面的依赖仍列在 `contracts[].consumers`，其 `plugin` 为 `null`。SDK 的 `page.state@1` 来源 ID 是 `builtin`，没有所属插件。
| `GET /api/companions` | 返回 `links`，每项包含 `id, name, online, visible` |
| `POST /api/companions/pair` | 发送 `{"page":"页面名"}`，返回 `id, code, expires_in` |
| `DELETE /api/companions/<id>` | 撤销授权及待用配对码，清除关联数据和操作 |

托管 Python 服务按旋钮循环、正在显示的临时页和生效的快捷指令分别计算需求。最后一个使用者退出后回收对应进程。已授权启用但没有运行需求时，`host.enabled=true`、`host.state=idle`。此时调用 `start` 或 `restart` 仍然待机。

配套程序使用 `X-Neos75-Companion` 请求头。`POST /api/companion/v1/connect` 用一次性密钥换取令牌，`POST /api/companion/v1/sync` 用专用令牌同步状态与操作。配套程序无需读取 `service.json`。

## 网络收音机

`keep_playing` 仅控制切页时是否继续收听。最后一个收音机页面移出循环且不再临时显示时，播放立即结束，旧播放地址失效，电台收藏和音量保留。只读订阅和快捷指令监听不能延长播放。此时 `in_cycle=false`，播放控制返回 409。

- `GET /api/radio` 返回播放状态、音量和电台摘要。`POST /api/radio/action` 接收 `{"action":"select","params":{"id":"cnr1","play":true}}`。另支持 `toggle`、`play`、`pause`、`next`、`prev`、`next_group`、`set_volume`、`toggle_mute` 和宿主的 `report_player`。
- `GET/PUT/POST /api/radio/stations` 读取、替换、添加电台。`DELETE /api/radio/stations/<id>` 删除电台，`POST /api/radio/stations/reset` 重置列表。完整电台地址可能包含私人参数。
- `POST /api/radio/import-m3u` 接收 `{"text":"播放列表","group":"自定义","replace":false}`。`GET /api/radio/search?q=&country=&tag=&limit=20` 搜索公共目录。`POST /api/radio/probe` 接受 `id` 或 `url`。
- `POST /api/radio/playback` 返回当前会话的主备音源，优先上次成功播放的来源。`sources[].index` 为原始序号（主源为 0），播放器在 `report_player` 中通过 `source` 回传，只有当前会话的 `playing` 确认会更新偏好。播放器使用不含主令牌的 `GET /api/radio/play/<key>`。暂停或切台后旧地址失效。
- 内置电台与电台目录的固定 HTTPS 域名支持系统 HTTP CONNECT 代理和 TUN 的 Fake-IP。自定义域名仍需解析成公网 IP，重定向和 HLS 分片也逐次检查。运行日志记录连接失败的域名和原因，省略路径和查询参数。
- 开发环境下可用 SDK 虚拟环境运行 `python tools/smoke_radio.py`，通过 Electron 静音实播每条内置音源。可附加电台 ID 仅测指定电台，例如 `python tools/smoke_radio.py cnr1 jazz24`。测试需要联网，不使用当前服务或键盘。

## 画中画投屏

切页暂停采集。最后一个投屏页面移出循环且不再临时显示时，清空采集授权、窗口信息和缓存帧，重新加入后需手动开始投屏。离线时更新投屏设置返回 409。

- `GET /api/pip` 读取状态。`PUT /api/pip` 更新 `armed`、`mode`（`auto_pip`、`window`、`screen`）、`source_id`、`source_name`、`fit` 和 `fps`。来源列表由桌面端枚举。
- `POST /api/pip/action` 支持 `toggle_fit` 和 `stop`。`POST /api/pip/status` 按 `capture_id` 报告来源失效或错误。
- `POST /api/pip/frame` 使用 `X-Pip-Capture` 指明采集会话，正文为 480×360 JPEG，上限 512 KiB。`GET /api/pip/latest.jpg` 读取最近画面，无有效帧时返回 404。
