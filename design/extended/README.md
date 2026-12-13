# Néos 75 扩展页设计与接入评估

**全部扩展页已毕业并合入内置页面库（12 个扩展页与 1 个封面流样式），通用能力与数据订阅平台已落地。** 本批页面与封面流样式的创意灵感致谢社区用户 **coolmanman**。原先留在本目录做交互评审的 5 个数据源页面（`neos_weather`、`neos_calendar`、`neos_meeting`、`neos_lyrics`、`neos_typing`）已全部迁移至 [`design/neos/`](../neos/README.md)，本目录仅保留架构与边界记录。

这套能力沿用现有屏幕固件。屏幕继续接收电脑渲染出的画面和局部更新。服务端可以提供任意数量的候选页，用户同时选用的电脑端轮播位仍为 [8 个](../../sdk/src/neos75screen/constants.py)。

## 已合入内置页面库的全部扩展页

下表中的页面均已放入 [内置页面库](../neos/README.md)，通过 `GET/PUT /api/capabilities` 与 `PUT/DELETE /api/widget/feeds/{channel}` 接入真实数据，默认轮播、用户设置与旋钮绑定保持兼容。

| 页面 | 订阅主题 | 设计取舍与可复用能力 | 边界与隐私策略 |
| --- | --- | --- | --- |
| [专注计时](../neos/neos_pomodoro.html) | — | 倒计时占表盘中央，轮次收在下方。用 `DATA.now` 和截止时间计算，支持专注、短休、长休和手动调整 | 首次显示才开始；重新加载会重置 |
| [立体声电平](../neos/neos_vu.html) | `data-audio` | 左右声道输出峰值（dBFS）与 24 段频谱，沿用 `data-audio` 按需采集 | 仅前台可见时采集系统音频 |
| [世界时钟](../neos/neos_worldclock.html) | — | 四城或双城，浏览器按 IANA 时区计算日期、夏令时和非整点时差 | 昼夜符号按当地 6:00 / 18:00 划分 |
| [状态灯牌](../neos/neos_onair.html) | `status` | 保留样式选项与页内旋钮换档，并支持通过 `PUT /api/widget/feeds/status` 临时覆盖模式与附言，到期自动恢复保存选项 | 仅显示灯牌状态，不控制系统勿扰或麦克风 |
| [封面流](../neos/neos_cover.html) | `media_history` | `neos_cover?style=coverflow` 与大封套、黑胶共用入口，消费通用 `media_history` 数据源展示最多四张历史封面（自动排除当前曲目），跨页、切样式与重启后保留；离线直开保留页面内回退 | 默认开启、按保留时长（24 小时 / 7 天 / 30 天 / 永久）自动清理，可随时一键清空；库预览不泄露真实历史，自定义页需显式授权 |
| [双向网速](../neos/neos_network.html) | `traffic` | 共用 [SystemProvider](../../sdk/src/neos75screen/live/providers.py) 单次采样，按需下发最近 60 秒双向历史，支持叠加 / 分离与 `MB/s` / `Mbps` | 计数器重置与休眠唤醒自动重置基线，不产生负数或尖峰 |
| [键位速查](../neos/neos_keymap.html) | `keymap` | 只读订阅电脑端旋钮配置与 [KeyboardControl](../../sdk/src/neos75screen/service/keyboard.py) 缓存的 VIA 摘要，零额外 VIA 轮询 | 排除宏正文、程序路径和受保护复位键；自定义页需显式授权 |
| [任务与额度](../neos/neos_agent.html) | `agent:{channel}` | 接收本地鉴权推送（`PUT/DELETE /api/widget/feeds/agent[:名称]` 与 `neos75ctl feed push`），任务与用量独立 TTL | 默认不扫描本机会话目录；到期或清除立即递增 `rev` 并刷新缓存 |
| [逐时天气](../neos/neos_weather.html) | `weather:{city}` | 按默认城市或页面指定城市定时拉取 Open-Meteo 实况与未来 6 小时温度曲线，支持摄氏 / 华氏转换与磁盘缓存 | 绝不按 IP 自动定位；断网自动回退带时间戳的 `stale` 缓存 |
| [日程](../neos/neos_calendar.html) | `calendar` | 优先读取本机系统日历（macOS / Windows），并可选接入 ICS 订阅链接或本地 `.ics` 文件，展示当月圆点与下一场倒计时 | 订阅地址与路径仅保留在服务端；库预览不泄露真实日程；明确区分未授权、未检测到日历与暂无后续日程 |
| [会议状态](../neos/neos_meeting.html) | `audio traffic` | 同屏显示系统默认麦克风静音状态、主音量、输出设备名与最近 60 秒双向网速波形 | 权限缺失或无采集设备时显示「未知」；仅前台订阅时轮询 |
| [随歌](../neos/neos_lyrics.html) | `lyrics` | 随 [MediaClock](../../sdk/src/neos75screen/live/providers.py) 同步滚动双语歌词，优先匹配本地 `.lrc` 文件夹，可选联网查词 | 切歌先清空并按代数丢弃迟到结果；无歌词时优雅回退为曲目与封面氛围 |
| [打字节奏](../neos/neos_typing.html) | `typing` | 速度表盘、今日峰值、敲击总数与连续输入时长，10 秒滑动窗口估算 WPM，闲置 5 秒归零 | **默认关闭（opt-in）**；仅传递无参敲击脉冲，绝不记录键值、字符或逐键时间线，过滤注入按键 |

## 通用能力与数据订阅平台

底层按页订阅协议（[feeds.py](../../sdk/src/neos75screen/live/feeds.py)）与服务接口（[API.md](../../sdk/src/neos75screen/service/API.md)）现已泛化为完整平台：

1. **内置数据源能力管理（`/api/capabilities`）**：服务端统一管理内置数据源（`weather`、`calendar`、`audio`、`lyrics`、`media_history`、`typing`），应用设置中的「页面数据源」提供统一的配置、开关、刷新与清空入口，CLI 提供 `neos75ctl capability list|set|refresh|clear`。
2. **三类外部推送频道（`/api/widget/feeds/{channel}`）**：
   - `agent` / `agent:<名称>`：结构化 AI 任务进度与套餐用量。
   - `status` / `status:<名称>`：状态灯牌临时覆盖（`mode` + 可选 `sub` + `ttl`）。
   - `custom:<名称>`：通用 JSON 推送频道（上限 16 KiB、嵌套 ≤ 6 层、支持可选 TTL），默认对所有自定义页面开放订阅，便于用户或脚本快速打造任意数据看板。
3. **权限与隐私隔离**：
   - `traffic`、`weather` / `weather:*`、`status` / `status:*`、`custom:*` 默认对内置页和自定义页开放读取。
   - `keymap`、`calendar`、`audio`、`lyrics`、`media_history`、`typing`、`agent*` 对自定义页默认关闭，需通过 `settings.feed_grants` 显式授权。
   - 隐私敏感主题（如 `calendar`、`media_history`、`typing`）绝不写入磁盘缓存的页面库预览图。

## 离线复核命令

在仓库根目录可直接用 `neos75ctl check` 离线检查各内置页面的示例态、空态与异常态：

```powershell
sdk/.venv/Scripts/neos75ctl check neos_weather -o weather.png --json
sdk/.venv/Scripts/neos75ctl check neos_weather --data '{"feeds":{"weather":{"v":1,"rev":1,"state":"empty","value":null}}}' -o weather_empty.png --json
sdk/.venv/Scripts/neos75ctl check neos_calendar --data '{"now":1797147960000}' -o calendar.png --json
sdk/.venv/Scripts/neos75ctl check neos_calendar --data '{"now":1797147960000,"feeds":{"calendar":{"v":1,"rev":1,"state":"permission_required","value":null}}}' -o calendar_perm.png --json
sdk/.venv/Scripts/neos75ctl check neos_meeting --data '{"net":null,"feeds":{}}' -o meeting_unknown.png --json
sdk/.venv/Scripts/neos75ctl check neos_lyrics -o lyrics.png --json
sdk/.venv/Scripts/neos75ctl check neos_typing --data '{"feeds":{"typing":{"v":1,"rev":1,"state":"disabled","value":null}}}' -o typing_off.png --json
```
