# 页面插件

一张时钟页面仍然只要一个 HTML。计数、倒计时等逻辑可以直接用已有的 `state` 和 `timer`。需要读本机文件、连接外部账号、运行模型或接入已有程序时，可以让独立进程负责数据和业务逻辑。页面只管画面，桌面端提供安装、授权、进程管理、选项、旋钮和前后台通知。

## 在桌面端试用

1. 在左侧选择「插件」，点磁盘空间旁的「安装示例」。安装其他插件时选「安装插件」，然后选择含 `neos75.json` 的文件夹。
2. 核对来源与后台程序，选「安装并启动」。应用使用自带的 Python，启动后显示「运行中」。选择「仅安装」可以稍后再授权。取消会保留安装前的状态。
3. 点「磁盘占用」或「可用空间」的缩略图打开页面详情，将它们加入旋钮循环。切到对应页面后查看主目录所在磁盘的统计，点「切换单位」或使用绑定的旋钮动作在 GiB 和 GB 之间切换。两张页面共用一个服务。插件页和页面库的缩略图使用标明「示例」的演示数据。
4. 在页面旁或「插件」页中点「停止」。下次打开应用时，只有之前启用的插件会恢复运行。「撤销授权」会停止服务并保留页面。移除插件前先把相关页面移出旋钮循环，移除只删除安装副本并撤销授权，原目录会保留。

## 用 Agent 创建插件

从空目录的上一级运行以下命令。使用安装版时，以「复制 AI 提示词」中的 CLI 路径为准。`new` 和 `check` 可离线运行，其他命令连接本机服务。

```sh
neos75ctl plugin new ./myclock --json
neos75ctl plugin check ./myclock --json
neos75ctl plugin install ./myclock --json
neos75ctl plugin list --json
```

`new` 用目录名作为插件 ID，生成时间页面、Python 入口和清单。它不会覆盖已有目录。修改文件后用 `check` 检查清单、页面与服务绑定、入口语法和文件摘要。检查过程不执行插件。安装需要用户同意，CLI 安装只复制文件。后台执行需用户在桌面应用点击「授权并启动」。

`list` 的 `host` 包含 `authorized`、`enabled`、`state`、`error`。启动后等待 `running`，不要把 `starting` 当成就绪。若为 `error`，查看 `diagnostic` 中的入口、异常类型、文件和行号（若可用）。避免将账号信息或令牌写进调试输出。已获授权的插件可使用 `plugin start|stop|restart <id> --json` 管理。`plugin revoke <id> --json` 撤销授权，`plugin remove <id> --json` 卸载。每次修改已安装的文件后再次启动，都需要对新内容重新授权。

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
| `ctx.every(seconds, callback)` | 进入关联页面、切换页面或选项变化时立即执行，之后按间隔执行，后台暂停。支持 0.25 至 86400 秒 |
| `ctx.publish(value)` | 发布可序列化的完整 JSON 快照。一个同步周期只保留最新值，请为协议字段预留空间，整条消息最多 16 KiB |
| `ctx.on_action("units", handler)` | 接收页面声明的旋钮或桌面操作，参数包含 `seq`、`page` 和 `action` |
| `ctx.page`、`ctx.visible`、`ctx.options` | 当前页面标识、是否在前台、已声明的选项。初始化时为空，进入前台后填充 |
| `ctx.on_stop(callback)` | 正常停止、重启或卸载时逆序清理资源。清理窗口有限，阻塞进程会被强制结束 |

每次启动先重新校验授权与文件摘要，再用已校验的文件快照运行。工作目录临时创建，退出后回收。应用不会安装第三方依赖或执行安装钩子。程序通过进程内的上下文交互，无需读取主服务令牌或编写 HTTP 代码。所有托管服务首次同步后才显示「运行中」。一项服务启动失败、退出或失去心跳会停止整个插件后台并暂停自启。排除问题后手动重试。

## 声明一个包

在普通文件夹中放入 `neos75.json` 和声明的文件。以下是随软件提供的完整示例清单。

```json
{
  "schema": 1,
  "id": "storage",
  "name": "磁盘空间",
  "version": "1.0.0",
  "pages": [
    { "file": "storage_meter.html", "service": "disk" },
    { "file": "storage_free.html", "service": "disk" }
  ],
  "services": [{ "id": "disk", "name": "磁盘统计", "runtime": "python", "entry": "disk.py" }],
  "files": ["storage.css", "storage.js"]
}
```

- `pages` 声明 1 至 32 张页面。已有页面库按文件名识别页面，因此使用 `插件id_页面名.html`，重名会拒绝安装。插件与服务 ID 使用小写字母开头的英文字母、数字、短横线、下划线，最长 48 字符。
- `services` 可省略。一个插件能组合多项服务，一张页面最多绑定一项，多张页面可共享一项。每个服务必须被引用。`runtime: "python"` 和 `entry` 指定托管入口，每包最多 8 个。未声明 `runtime` 的服务沿用外部配对协议，宿主不会尝试运行它。
- `files` 可包含脚本、样式、图片和说明等附属文件。每个文件只列一次。第一版限同级普通文件，支持英文、数字、点、短横线、下划线，拒绝链接、路径和重名。清单上限 64 KiB，全包至多 128 个文件、32 MiB。
- 安装前检查清单，确认时重新计算全部文件摘要，再从暂存目录整体换入。版本号用于展示，升级需先移除旧版。安装后只读取安装副本。可编辑源码目录中的原件并重新安装。
- 插件目录中的 HTML 使用相对路径加载同包文件。沿用 `neos75:title`、`neos75:options` 和 `neos75:actions`。关联服务的页面在 body 声明 `data-feeds="companion"`，需要接收操作时加 `data-control="companion"`。在 `window.neos75Update(frame)` 中处理 `frame.feeds.companion.value`。更新是增量的，省略该字段时保留旧值，收到空值或 `feeds_reset` 时重置。独立 HTML 也可以这样声明，配对只绑定该文件的规范路径。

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

安装版沿用根目录中的 `settings.json`、`pages.json`、`knobs.json`、`service.json` 和 `design/custom/`。插件副本在 `plugins/<id>/`。授权记录（`plugin-grants.json`）、外部配对摘要、电台收藏、持久页面状态和计时器在 `state/`。首次启动将预览目录里旧的页面状态、计时器、电台数据复制到新位置，跳过已有目标，保留旧文件供回滚。完成后写入标记，避免已清除的数据再次出现。数据目录包含本机授权、备份和私人电台链接，分享时只打包自己的插件源码。

开发时可用 `NEOS75_HOME` 隔离数据和预览，`NEOS75_CUSTOM` 指定单文件页面目录。安装包的内置示例位于资源目录 `examples/storage`。
