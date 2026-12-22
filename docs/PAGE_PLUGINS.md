# 页面插件

一张时钟页面仍然只要一个 HTML。计数、倒计时等逻辑可以直接用已有的 `state` 和 `timer`。需要读本机文件、连接外部账号、运行模型或接入已有程序时，可以让独立进程负责数据和业务逻辑。页面只管画面，桌面端提供安装、授权、进程管理、选项、旋钮和前后台通知。

## 在桌面端试用

1. 在左侧选择「插件」，展开列表底部的「示例插件」，点「安装磁盘空间示例」。安装其他插件时选「安装插件」，然后选择含 `plugin.json` 的文件夹。
2. 核对来源与后台程序，选「安装并启用」。应用使用自带的 Python，在「高级管理」中可以查看运行状态。选择「仅安装」可以稍后再授权。取消会保留安装前的状态。
3. 点「磁盘占用」或「可用空间」的缩略图打开页面详情，将它们加入旋钮循环。切到对应页面后查看主目录所在磁盘的统计，点「切换单位」或使用绑定的旋钮动作在 GiB 和 GB 之间切换。两张页面共用一个服务。插件页和页面库的缩略图使用标明「示例」的演示数据。
4. 移出其中一页，另一页仍可使用磁盘统计。最后一页移出后，如果没有临时页或快捷指令在用，服务进程会退出。点「停用」可禁止按需启动。「撤销授权」会停止服务并保留页面。移除插件前先把相关页面移出旋钮循环，移除只删除安装副本并撤销授权，原目录会保留。

## 在另一台电脑上安装同一份插件

在「插件」左侧搜索插件或页面。选中「内置插件」下的项目，在右侧打开「高级管理 → 查看文件」。复制包含 `plugin.json` 的整个目录。在另一台没有该插件的电脑上，用「安装插件」选择副本。自行安装的副本出现在「自行安装」中。相同 ID 只允许安装一次，不能覆盖预装包。两处使用相同的清单、依赖解析、数据源选择和运行时。可停用的服务显示开关，自行安装的目录可以移除。

插件由页面、服务和资源组合。每项服务声明自己的运行方式，互相独立。

| 运行方式 | 适用场景 | 生命周期 |
|---|---|---|
| `python` | 普通开发者的 Python 服务，入口为 `apply(ctx)` | 用户授权后在独立子进程中运行。放到应用目录也需要授权 |
| `provider` | 需要宿主内部事件、配置、缓存和调度的服务，例如逐时天气 | 宿主读取包内代码，调用 `apply(ctx)` 注册服务，按页面需求运行 |
| `host` | 将已有的帧、系统或推送通道接入能力目录，例如频谱和键盘状态 | 无脚本入口，由宿主负责采集、推送和设备访问 |

运行权限与安装来源分开。后两种涉及宿主权限，需要目标版本的 `plugin-index.json` 中有同一份包的完整摘要。它只保存应用构建时确认的内容。复制到用户目录不会降级，修改文件、仿造 ID、加入自制索引或放进预装目录都不能取得权限。跨版本迁移时，目标应用可能不认可旧包。开发新的服务请用 `python` 和公开的能力接口。硬件协议、原生捕获、公共字体和官方背景资源随宿主提供。

## 内置功能和页面库

插件管理按功能分组。同一插件可以提供多项能力，页面只订阅自己需要的部分。歌词、播放历史和打字统计等开关各自独立，打字统计默认关闭。

| 插件 | 提供的功能 |
|---|---|
| 时间 | 本地时间、专注计时 |
| 媒体播放 | 正在播放、封面、歌词、播放历史、音频频谱 |
| 系统监控 | 系统指标、网络流量 |
| 键盘 | 键盘状态、按键布局、打字统计 |
| 外部数据 | 任务进度与额度、在线状态、自定义数据 |

天气、日程日历、网络电台、画中画投屏和音频设备各自独立。照片、视频、屏保、互动娱乐和桌面小工具从「屏幕页面」的页面库添加。

开发内置页面时，先看已有能力能否满足需求。只需组合已有能力的独立页面登记在 `design/pages.json`。功能插件的页面与能力登记在 `design/plugins.json`，其中 `services` 只列能力 ID。构建器从 SDK 的 `live/contracts.py` 生成完整的 `plugin.json`，并检查页面和能力归属。第三方插件仍使用下文的完整清单。

页面存档 `page.state@1` 由 SDK 直接提供，无需安装插件。内置页面使用 `widgetState()` 保存自己的字段，页面名和存档命名空间保持不变。前台秒表可用 `widgetTimeline()`，独立后台倒计时可用 `state` 的 `countdown` 规则。SDK 的 `live.intervals.advance` 根据截止时间推进阶段，专注计时用它在电脑唤醒后恢复进度。

源码运行和应用构建都会生成 `bundled-plugins/<id>/` 与独立的应用索引。编辑原始页面、服务和分发清单后，重新启动服务即可生成副本。生成目录不提交到仓库。

## 组合页面和服务

插件是安装单位，页面通过有版本的能力标识订阅数据。普通 HTML 可以继续独立导入。安装时请选包含 `plugin.json` 的目录。旧版 `neos75.json`、`neos75:*`、`window.neos75Update` 和 `neos75ctl` 仍可使用，同一目录只保留一份清单。

清单只声明内容，无需选择插件类型。用 `pages` 列出页面，用 `services` 列出服务，空列表可以省略，至少要有一项内容。页面用 `requires` 和 `optional` 声明需求，服务用 `provides` 声明能提供的数据。同一页面可组合多个来源，同一来源也能供多张页面使用。

创建时可重复使用 `--template`。例如 `screenctl plugin new ./clock --template page --template provider --json` 会把两份示例放进同一个目录。省略参数或使用旧写法 `--template bundle` 效果相同。模板名不会写进清单。

先请 Agent 查询已有能力，再决定是否创建服务。下面的命令会创建两个可以独立安装的插件，使用安装版时以「复制 AI 提示词」中给出的命令路径为准。

```sh
screenctl capability list --json
screenctl capability describe media.lyrics@1 --json
screenctl capability providers media.artwork --json
screenctl plugin new ./clocksource --template provider --json
screenctl plugin new ./dial --template page --json
screenctl plugin check ./clocksource --json
screenctl plugin check ./dial --json
```

在「插件」安装两个目录，授权启动时钟服务。打开表盘的页面预览，在「高级设置」中点「允许读取」并确认。若有多个来源，先选时钟服务。最后把表盘添加到旋钮。也可以在用户要求安装时用 `screenctl plugin install ./dial --json` 复制文件，运行授权由用户在桌面端确认。

```sh
screenctl plugin list --json
screenctl plugin dependencies dial --json
screenctl plugin logs clocksource --json
```

`new` 和 `check` 支持离线使用，不执行插件入口。其余命令连接本机服务。`logs` 显示本次运行最近的 50 条生命周期事件，不保存脚本输出。子进程启动后等待 `host.state` 变为 `running`。按需服务启用时为 `enabled`。出错时查看 `host.diagnostic` 中的入口、异常类型、文件和行号。已获授权的插件可用 `plugin start|stop|restart <id> --json` 管理。`plugin revoke <id> --json` 撤销运行授权，`plugin remove <id> --json` 卸载。更改安装副本后再次运行需要重新授权。

## 声明依赖和读取数据

```json
{
  "schema": 1,
  "id": "desk",
  "name": "桌面仪表",
  "version": "1.0.0",
  "pages": [{
    "file": "desk_main.html",
    "requires": ["system.stats@1"],
    "optional": ["storage.disk@1", "audio.spectrum@1"]
  }]
}
```

- `requires` 缺失时桌面端提示安装、选择或启用。页面仍可打开以便用户排查。可选能力 `optional` 缺失时页面自行降级。
- 每种依赖列表最多 16 项。标识使用点分小写名称及正整数主版本，精确匹配。一张页面不能同时请求同名的不同版本。服务可用 `fields` 为每项输出列出字段名，供开发工具发现。字段名用作说明，宿主不校验业务字段类型。
- 入口使用 `window.screenUpdate(frame)`。读取 `frame.feeds?.["system.stats"]?.value` 和 `frame.feeds?.["storage.disk"]?.value`。键名省略版本。数据按增量发送，缺省时保留上一帧，收到 `feeds_reset` 或空值时清理旧值。图片、频谱等高频数据保留帧通道，已有页面的顶层字段和 `data-feeds` 继续工作。
- 自定义服务只可发布清单声明的能力。声明一个输出时 `ctx.publish(value)` 即可。多个输出用 `ctx.publish(value, capability="home.climate@1")` 分别发布。同包只有一个匹配服务时自动连接，有多个时在页面的「高级设置」中选择，声明顺序不会影响结果。跨插件订阅需要为每张页面选择来源，不会因安装同名服务而自动换源。
- 外部订阅只传递前台需求，服务可检查 `ctx.visible`。只有同包显式绑定的 `service` 能接收页面标识、选项和旋钮操作。不要依赖其他插件的路径、进程或令牌。
- 选中插件即可查看页面和常用设置，展开「高级管理」可以查看它使用的其他插件。有多个来源时，可以在对应插件中设置默认来源，或在页面的「高级设置」中单独指定。歌词和封面可设置优先来源，日历可以合并另一来源的日程。原生天气按城市选项分实例。第三方天气输出为共享快照。投屏画面和设备控制保留在宿主内。停用、撤销和卸载不会自动授权其他第三方服务。

## 托管服务的入口

```python
from datetime import datetime


def apply(ctx):
    def tick():
        ctx.publish({"time": datetime.now().strftime("%H:%M:%S")})

    ctx.every(1, tick)
```

每个托管服务在独立进程内调用一次同步函数 `apply(ctx)`。同包的多个页面可以共享此上下文。使用标准库和清单内声明的同级模块。不要永久阻塞入口或回调。

| 接口 | 行为 |
|---|---|
| `ctx.every(seconds, callback)` | 出现前台需求、同包绑定页面或其选项变化时立即执行，之后按间隔执行，后台暂停。支持 0.25 至 86400 秒 |
| `ctx.publish(value)` | 发布可序列化的完整 JSON 快照。一个同步周期只保留最新值，请为协议字段预留空间，整条消息最多 16 KiB |
| `ctx.on_action("units", handler)` | 接收页面声明的旋钮或桌面操作，参数包含 `seq`、`page` 和 `action` |
| `ctx.page`、`ctx.visible`、`ctx.options` | 当前页面标识、是否在前台、已声明的选项。初始化时为空，进入前台后填充 |
| `ctx.cycle_options` | 快捷指令在后台订阅服务时，若旋钮循环中只有一张同包页面直接绑定此服务，则提供其已声明的选项。其他情况为 `None` |
| `ctx.run_io(fn, *args, **kwargs)` | 在单独的线程中执行网络请求，等待结果期间保持心跳。请求仍需自行设置超时。请在返回后再调用 `ctx.publish` |
| `ctx.on_stop(callback)` | 正常停止、重启或卸载时逆序清理资源。清理窗口有限，阻塞进程会被强制结束 |

每个已启用的 Python 服务按需启动。旋钮循环中的页面、正在显示的临时页和生效的快捷指令可以共用服务。没有使用者时，插件显示「按需待机」或 `host.state=idle`，不会保留子进程。重新打开应用仍按这条规则启动。页面库预览不会启动 Python 服务。

每次启动先重新校验授权与文件摘要，再用已校验的文件快照运行。每个服务使用独立临时目录，退出后回收。应用不会安装第三方依赖或执行安装钩子。程序通过进程内的上下文交互，无需读取主服务令牌或编写 HTTP 代码。所需服务首次同步后才显示「运行中」。一项服务启动失败、异常退出或失去心跳会停止整个插件后台并暂停自启。排除问题后手动重试。

最后一个使用者退出时，宿主撤销同步凭证，通知子进程退出。清理超时后，Windows 关闭作业对象，macOS 终止进程组。托管程序仍有当前系统用户的权限，运行期间没有 CPU 或内存配额。请只授权可信的插件。自行配对的外部程序由其启动者管理。

## 声明一个包

在普通文件夹中放入 `plugin.json` 和声明的文件。以下是随软件提供的完整示例清单。

```json
{
  "schema": 1,
  "id": "storage",
  "name": "磁盘空间",
  "version": "1.0.0",
  "pages": [
    { "file": "storage_meter.html", "service": "disk", "requires": ["storage.disk@1"] },
    { "file": "storage_free.html", "service": "disk", "requires": ["storage.disk@1"] }
  ],
  "services": [
    { "id": "disk", "name": "磁盘统计", "runtime": "python", "entry": "disk.py",
      "provides": ["storage.disk@1"], "fields": {"storage.disk@1": ["total", "used", "free", "unit"]} }
  ],
  "files": ["storage.css", "storage.js"]
}
```

- `pages` 可省略，最多声明 32 张页面。至少提供一个服务或一张页面。页面库按文件名识别页面，建议使用 `插件id_页面名.html`，重名会拒绝安装。插件与服务 ID 使用小写字母开头的英文字母、数字、短横线、下划线，最长 48 字符。
- `services` 可省略。页面可以读取多个能力，最多绑定一项同包交互服务。未绑定页面的服务需声明公开能力。`runtime: "python"` 和 `entry` 指定托管入口，每包最多 8 个。未声明 `runtime` 的服务沿用外部配对协议，宿主不会尝试运行它。
- `files` 可包含脚本、样式、图片和说明等附属文件。每个文件只列一次。第一版限同级普通文件，支持英文、数字、点、短横线、下划线，拒绝链接、路径和重名。清单上限 64 KiB，全包至多 128 个文件、32 MiB。
- 安装前检查清单，确认时重新计算全部文件摘要，再从暂存目录整体换入。版本号用于展示，升级需先移除旧版。安装后只读取安装副本。可编辑源码目录中的原件并重新安装。
- 插件目录中的 HTML 使用相对路径加载同包文件。使用 `screen:title`、`screen:options` 和 `screen:actions`。关联服务的页面在 body 声明 `data-feeds="companion"`，需要接收操作时加 `data-control="companion"`。在 `window.screenUpdate(frame)` 中处理 `frame.feeds.companion.value`。更新是增量的，省略该字段时保留旧值，收到空值或 `feeds_reset` 时重置。独立 HTML 也可以这样声明，配对只绑定该文件的规范路径。

## 可选的外部程序接入

仅在需要桥接已有常驻服务或其他语言的程序时使用。外部程序自行管理进程，在页面详情中生成配对码。服务仅监听本机。将配对码拆成 `端口-一次性密钥`，只向 `http://127.0.0.1:端口` 发送 UTF-8 JSON，禁止重定向。两条路由均使用请求头 `X-Neos75-Companion`，拒绝带 Origin 的浏览器请求。

| 请求 | 请求头中的值 | 请求及返回 |
|---|---|---|
| `POST /api/companion/v1/connect` | 一次性密钥 | 发送 `{}`，返回 `{v, name, token}`。配对码两分钟有效，只能使用一次 |
| `POST /api/companion/v1/sync` | 上一步的 token | 发送 `{data?, epoch?, ack?}`，返回 `{v, epoch, visible, page, options, actions}` |

`data` 是最新完整快照，同一服务的关联页面共享。省略即心跳。请求体上限 16 KiB，JSON 深度上限 6，每秒 5 次，突发上限 12 次。建议前台每 500 毫秒、后台每 2 秒同步，后台暂停昂贵采集。十秒没有同步会清空快照及积压操作。401 需要重新配对，413 减小消息，429 降低频率。

`visible` 表示关联页正在前台。此时 `page` 是页面文件名去掉扩展名，`options` 仅包含该页声明的选项及其默认值。后台返回 null 和空对象。每个操作记录 `{seq, page, action}`，切页后仍可按来源处理。只向在线服务发送前台操作，每项服务最多暂存 32 条。处理成功后回传同一 `epoch` 与已连续处理的最大 `ack`。未确认的操作可能重复投递，用 `(epoch, seq)` 去重。服务重启或重新配对时重置序列。队列不保证跨重启送达。

## 信任与存储

仅安装可信来源。预览也会执行 HTML 脚本。托管程序和外部程序均以当前系统用户权限运行，可以访问本地文件和网络。进程隔离和专用接口令牌无法限制系统级访问。不要把主服务令牌、账号密钥、用户隐私放进页面、选项或示例目录。声明了同一服务的页面共享数据，敏感数据应拆成单独的服务。录屏、键盘写入、固件升级等仍由宿主管理。

| 内容 | macOS | Windows |
|---|---|---|
| 数据根目录 | `~/Library/Application Support/neos75screen` | `%APPDATA%\neos75screen` |
| 可重建预览 | `~/Library/Caches/neos75screen/previews` | `%LOCALAPPDATA%\neos75screen\previews` |

安装版沿用根目录中的 `settings.json`、`pages.json`、`knobs.json`、`service.json` 和 `design/custom/`。插件副本在 `plugins/<id>/`。数据源选择（`plugin-sources.json`）、授权记录（`plugin-grants.json`）、外部配对摘要、电台收藏、持久页面状态和计时器在 `state/`。首次启动将预览目录里旧的页面状态、计时器、电台数据复制到新位置，跳过已有目标，保留旧文件供回滚。完成后写入标记，避免已清除的数据再次出现。数据目录包含本机授权、备份和私人电台链接，分享时只打包自己的插件源码。

开发时可用 `NEOS75_HOME` 隔离数据和预览，`NEOS75_CUSTOM` 指定单文件页面目录。安装包的内置示例位于资源目录 `examples/storage`。

## 快捷指令

### 示例插件

安装与当前宿主同版本的示例并授权运行。向桌面应用提供下列环境变量后重启应用和服务。宿主只向内容与随附示例完全一致的已授权插件传递各自的变量。修改过的副本不会继承令牌。

- [构建状态灯](../examples/ci_status/plugin.json) 可用 `NEOS75_GITHUB_TOKEN` 读取私有仓库。选择仓库和分支后，使用 `finished` 事件接收构建结果。
- [Home Assistant 面板](../examples/home_assistant/plugin.json) 使用 `NEOS75_HA_TOKEN`。默认地址为 `http://homeassistant.local:8123`。其他地址需同时设置 `NEOS75_HA_URL` 和面板地址，两者一致才会发送令牌。
- [行情盯盘](../examples/market_ticker/plugin.json) 使用 `alert` 事件。当涨跌幅绝对值达到阈值时提醒一次，回落至阈值以下后才会再次提醒。

要在切页后继续监控，请在旋钮循环中为每项服务保留一张配置好的页面，并启用对应快捷指令。没有匹配页面或有多张匹配页面时，示例会暂停后台查询，避免监控错误的目标。

### 设置指令

页面、信号、使用这些信号的指令可以分别发布或配置。一张页面可同时用于旋钮循环、屏保和临时显示，不需要声明页面用途。选择屏保或临时页面时可直接选页面库条目，也可复用循环里的具体配置。锁定期间只允许经过审核的离线屏保和黑屏。

在「插件」安装并授权「前台应用」示例。在「屏幕页面 → 快捷指令」新建指令，选择「前台应用标识」的「应用」字段，条件选「任一匹配」，填入 `us.zoom.xos,Zoom.exe`。添加「临时显示」并选择会议页，再添加「同步状态」并选择「会议中」。前台应用仅代表切换到了该应用，不能判断是否已加入通话。实际通话状态可由会议软件插件另行提供。

[示例插件](../examples/foreground/foreground.py)只发布 macOS 应用标识或 Windows 可执行文件名。它使用与其他后台服务相同的授权、启动和停止流程。被启用的指令订阅时，即使没有页面打开，服务定时器也会运行。指令本身不会启动未授权或已停止的插件。删除指令会取消这份订阅，不影响其他页面的订阅。

开发插件时，在服务的 `provides` 和 `fields` 中声明能力及可供指令使用的字段，然后在托管进程中发布数据。

```python
# 声明 build.progress@1 的 running、finished 两个字段
ctx.publish({"running": True}, capability="build.progress@1")
# 构建完成后，同一事件重试时复用 id，下一次完成时换新 id
ctx.publish({"running": False, "finished": {"id": "build-42", "text": "构建完成"}},
            capability="build.progress@1")
```

持续状态选「等于」等条件。一次事件选「收到事件」，首次订阅只记录基线，后续事件 ID 变化才触发。能力快照以最后一次发布为准。事件期间可显示消息、临时切页或更新状态。指令由用户选择和启用，插件不写旋钮槽位、不直接控制背光。具体配置见[快捷指令 API](../sdk/src/neos75screen/service/API.md#快捷指令)。
