# 把 AI 用量接到内置「任务与额度」页

用户说「把 Codex 还剩多少显示到小屏上」「绑定 API 用量」时，向本机服务推送真实用量，把接收同一频道的内置页放进旋钮循环。无需用户编写 HTML、手填服务令牌或修改 `feed_grants`。

## 1. 检查页面和频道

```sh
neos75ctl status --json
neos75ctl widgets --group neos --search neos_agent --json
neos75ctl pages --json
neos75ctl feed list --json
```

- `status` 的 `service` 为 `null` 或推送命令退出码为 3 时，需要先打开「Neos75 屏幕」。离线预览有示例数据，不能用来证明接入成功。
- 找到内置 `neos_agent`。如果库里只有同名自定义页，先说明名称冲突，不要给同名页授权。查看 `pages` 中的 `name`、`position` 和 `options`，结合 `feed list` 的 `topics` 判断是否已经在推送。已有真实用量时可直接复用，无需再装采集脚本。
- 单一来源默认推到 `agent`，页面省略 `channel`。已有同一来源的页或推送时沿用其频道。多来源分开，例如页面 `channel=codex` 对应推送 `agent:codex`。名称用 1–32 位小写字母、数字、下划线或短横线，首位是字母或数字。不要覆盖别的来源。仅在无法确认目标工具或频道时询问用户。

## 2. 取得真实用量并推送

用全局提示词给出的 Python 和 Skill 绝对路径运行 [用量脚本](../scripts/agent_usage.py)，源码版可用仓库的 `sdk/.venv`。示例里的 `--channel agent` 和 `feed push agent` 使用上步选好的完整频道。脚本不带 `--channel` 时只输出整理后的用量 JSON，带上时通过 SDK 推送，不改页面或工具配置。

### Codex 订阅

```sh
python -B scripts/agent_usage.py codex --channel agent
```

使用已登录的本机 Codex CLI 和 [Codex App Server](https://developers.openai.com/codex/app-server/) 的 `account/rateLimits/read`。按实际的 `windowDurationMins` 标注周期。已有 App Server 客户端也可以在 `account/rateLimits/updated` 时转发同样的数据。CLI 缺失或无套餐窗口时，确认用户所用的工具和计费方式。

### Claude Code 订阅

```sh
python -B scripts/agent_usage.py claude --channel agent
```

通过标准输入传入 [Claude Code 状态栏](https://code.claude.com/docs/en/statusline) 的 JSON。脚本只取 `rate_limits`，首个响应前或不支持的账号可能缺少此字段。接到已有状态栏时保留原命令和输出，把同一份输入传给脚本并单独处理其输出。避免在终端显示推送结果，不要记录完整输入。

### 其他工具、API 或已有脚本

从工具支持的接口、用量事件或用户已有统计读取真实数据。以下仅示范格式，**不要发送示例数字**。已有推送脚本只需改输出格式和频道。

```sh
neos75ctl feed push agent --source "工具名" --window "5 小时:32:15:30 重置" --window "本周:60" --quota-ttl 3600 --json
```

脚本可改用 `neos75ctl feed push agent --stdin --json`，标准输入为一个 UTF-8 JSON 对象。也可通过本机 API 向 `PUT /api/widget/feeds/agent` 写入同一对象。

```json
{
  "source": "工具名",
  "windows": [
    {"label": "5 小时", "used": 32, "reset": "15:30 重置"},
    {"label": "本周", "used": 60}
  ],
  "quota_ttl": 3600
}
```

- 一次发送全部 1–4 个周期。每个 `used` 是 **已用百分比**，范围 0–100。剩余 68% 填 32。已用量除以同周期正数上限再乘 100 也可以。只有金额、余额或 Token 数且缺少总额时，先确认预算。不要把上下文占用率或单次对话用量当作套餐额度。
- `reset` 可省略，建议使用本地日期和时间。`quota_ttl` 是数据有效秒数，范围 5–86400，默认 3600。缺数据时不要填零或反复延长旧数据的有效期。
- 推送时省略 `replace` 和无关字段，保留同频道的任务。只上报显示所需的摘要，不把 API 密钥、服务令牌、聊天正文或账号信息放进命令、日志或回复。

## 3. 将接收页加入旋钮

按需选择一条命令。已有匹配页就复用，按实际 `position` 调整其选项。没有时才追加。旋钮已有 8 个电脑页面时，请用户指定要换掉的页，不要重设整个循环。

```sh
neos75ctl pages add "neos_agent?view=quota" --json
neos75ctl pages add "neos_agent?view=quota&channel=codex" --json
neos75ctl pages options 9 view=quota --json
```

还要任务进度时用 `view=hybrid`。有任务时显示进度和前两个周期，空闲时自动显示全部额度。任务可独立更新，例如 `neos75ctl feed push agent --source Codex --state running --title "运行测试" --progress 60 --json`。只有任务时不会生成套餐数据。

## 4. 验证和持续同步

- 核对推送返回的 `channel`、`state=ready`、`has_quota=true`。再检查 `feed list --json` 的对应频道和 `pages --json` 的页号、视图、频道。告诉用户转到哪一页。只有屏幕已在该页且显示中时，才用 `screenshot` 验证实屏。
- 持续同步优先复用已有用量事件、钩子或用户指定的调度方式。保留原配置，避免重复安装。更新频率应低于数据源限流且刷新间隔短于有效期。服务重启后需重新推送。区分「本次已显示」与「自动更新已验证」，后者要看到下一次真实更新和递增的 `rev`。
- 停用时撤下本次添加的同步逻辑。只清用量用 `neos75ctl feed clear agent --part quota --json`，任务仍保留。
