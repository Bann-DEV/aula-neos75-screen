---
name: neos75-screen
description: >-
  通过 neos75ctl 管理 AULA Neos75 键盘、480×360 屏幕和双旋钮。用于选择内置页、
  显示 AI 订阅额度、API 用量、Codex 或 Claude Code 任务进度、制作或调试自定义 HTML 屏幕页，
  以及改键、宏、高级键、键盘灯光、性能设置与备份恢复。
---

# AULA Neos75 Full Control (Screen, Custom Pages, Knobs & Keyboard)

A single local service, `neos75d`, owns the keyboard's 480x360 screen and exposes both the screen engine and
the keyboard's VIA/Vial controller over a localhost HTTP API. Use `neos75ctl` (always pass `--json` and parse
the output; exit codes: `0` ok, `1` error, `2` bad usage/unknown item, `3` service not running).

**Safety rules (strict):**
- Everything goes through `neos75ctl` or the local HTTP API (`neos75d`). **Never open the HID device yourself, never flash firmware.**
- Never write reboot/erase keycodes (`QK_BOOT`, `EE_CLR`, `LCD_RST`); the service's `SafeApi` refuses them.
- Before changing keyboard settings, the first `kb status` (or any write) automatically creates a backup (`keyboard_backup.json`); `kb restore` writes it back anytime.

---

## 1. Inspect First

```bash
neos75ctl status --json                        # service, device, battery, runner, fps, pages, paths (root/custom_dir/data_dir)
neos75ctl widgets --json                       # full page library: name, title, description, group, category, options, fps, path
neos75ctl widgets --group custom --json        # only user custom pages (also supports --category music|clock|system|focus|media|custom, --search QUERY)
neos75ctl screenshot -o screen.jpg --json      # what the screen shows right now (Read the JPEG to see it)
```

If the service is not running (exit `3`), offline commands (`pages`, `widgets`, `settings`, `knobs`, `new`,
`check`, `preview --offline`, `custom`) still work by editing `%APPDATA%\neos75screen\` (or `~/Library/Application Support/neos75screen/` on macOS), which the service picks up on start. For live screen or VIA keyboard commands, ask the user to open the desktop app (`Neos75 屏幕`) or start `neos75d`; `neos75d --fake` is always safe for offline testing without hardware.

### 先选内置页和数据源

用户说「在小屏上显示……」时，先用 `widgets --search 关键词 --json` 查内置页和选项，用 `pages --json` 查现有配置。能用内置页就接入数据，用户明确要自定义设计或内置页无法表达时再进入第 2 节。

- **AI 订阅、API 用量、还剩多少、5 小时 / 周额度、任务进度**。先读取 [任务与额度接入指南](references/agent-usage.md)，按指南复用内置 `neos_agent` 和 `agent` 频道。只看用量选 `view=quota`。无需新建 HTML 或给自定义页授权。
- 天气、日历、歌词等内置数据源见第 6 节的 `capability` 命令。临时状态灯牌用 `neos_onair` 和 `status` 频道。
- 新建或编辑自定义页面时再读 [页面开发参考](reference.md)。

---

## 2. Custom Screen Pages

The keyboard screen is a 480x360 Chromium viewport (rendered in headless Chrome/Edge over DevTools CDP). Any
local `.html` page placed in `custom_dir` (or any folder added to `extra_dirs`) becomes a real page in the
screen knob cycle, with live system/media/audio/clock/keyboard telemetry and configurable options
that automatically render a native settings form in the desktop app.

### 2.1 Locate directories & list custom pages

```bash
neos75ctl custom dir --json                    # exact paths: custom_dir, neos_dir, widgets_dir, official_dir, extra_dirs, data_dir
neos75ctl custom list --json                   # list all custom + extra pages with paths and metadata
neos75ctl custom dirs show --json              # inspect extra page folders
neos75ctl custom dirs add /path/to/dir --json  # add an external folder of .html pages
neos75ctl custom dirs remove /path/to/dir --json
```

### 2.2 Create a new custom page from a layout template

Choose the layout that best fits the user's request (`strip`, `full`, or `blank`):

```bash
neos75ctl new my_page --title "我的页面" --description "一句话说明" --layout strip --json
neos75ctl new my_dash --title "仪表盘" --description "带状态栏" --layout full --fps 2 --json
neos75ctl new my_viz  --title "频谱"   --description "实时频谱" --layout blank --fps 15 --audio --json
```

- `--layout strip` (default): Néos left strip (`page5_bg.jpg` at `19,18`, content area `x: 130..460`, `data-status="off"`, keeps `page-pill`).
- `--layout full`: Néos full stock background (`page1_bg.jpg`..`page6_bg.jpg`), keeps the live stock status bar (battery + charging + BT/wired/2.4G dots) and `page-pill`.
- `--layout blank`: Full-bleed 480x360 pure black canvas (`data-status="off" data-pill="off"`), ideal for full-screen visuals, photos, retro clocks, or custom dashboards.
- `--fps N` sets the optional starting rate (`data-fps`). Omit it for automatic pacing from 12 fps.
- `--audio` adds `<body data-audio>` so live `lvl_l`, `lvl_r`, and 24-band `spec` capture runs while this page is shown.
- `--folder DIR` / `--force`: write to a custom folder or overwrite an existing file. (`custom new` is an alias.)

### 2.3 Edit the HTML (Rules & Craft)

Full data fields, exact pixel coordinates, all 3 skeletons, CSS classes, option schemas, and troubleshooting are in [reference.md](reference.md). Key rules:

1. **Exact viewport & stable layout**: 480x360, `overflow: hidden`, black `#000` background. Any visual approach works (DOM, SVG, Canvas 2D, Grid/Flex, skeuomorphic or minimal) — just keep structural elements anchored so variable-length text, empty fields (`""`), CJK/Latin line-height differences, or changing digit widths (`0%` -> `100%`; `tabular-nums` helps) don't unintentionally shift surrounding chrome.
2. **Live data contract & clean states**: include `../widgets/data.js`, define `window.render = () => { ... }` reading `DATA.*`, and call `render()` once. For incremental feeds (e.g. `<body data-feeds="custom:myfeed">`, `state:my_app`, `timer`, `weather`, `status`, `traffic`), read `widgetFeed("...")` and handle empty / stale / disabled states cleanly. Design intentional idle/missing states (`!DATA.has_media`, empty `artist`, `dur === 0`, `temp == null`, `kb_battery == null`), and skip redundant DOM writes when values haven't changed (`widgetDOM.*` helpers in `data.js`) so static scenes settle cleanly.
3. **Offline-friendly fonts & assets**: prefer bundled local fonts (`MiSans` via `../neos/neos.css`, local `.woff2` under `../vendor/` or beside the page) and local assets so typography renders reliably offline, unless the user's page specifically pulls live web content.
4. **Status bar & page pill**: include `../neos/status.js` **after** your inline `<script>`. Use `<body data-status="off">` when the background has no stock status bar, and `data-pill="off"` (or `data-pill="x,y"`) to hide/move the `Page N` pill.
5. **Let the runner pace animation** using measured render and frame acknowledgement times. Omit both FPS attributes by default. Use `data-max-fps` to cap the rate or match it to `data-fps` for a fixed target. Advance animation by `DATA.frame.dt_ms` only when `DATA.frame?.active`. Keep motion local for 16x16 tile updates. `data-quality="30..95"` tunes JPEG quality (default 88).
6. **App-configurable options, category, credits & quick style variants**: declare `<meta name="neos75:title">`, `<meta name="neos75:description">`, optional `<meta name="neos75:category" content="music|clock|system|focus|media|custom">` (custom pages default to `custom` and always remain visible under「我的页面」), optional `<meta name="neos75:credit" content="...">` or `<meta name="neos75:credits" content='[{"label":"灵感来源","text":"...","url":"https://..."}]'>` (shown in the desktop page drawer; only `https://` links are clickable), and `<meta name="neos75:options" content='[...]'>` (`text`, `number`, `file`, `select`, `bool`; set `"quick": true` on a style/mode option, or declare multi-option combo presets via `<meta name="neos75:variants" content='[{"label":"...","options":{...}}]'>`). Add `<body data-live-options>` and read `DATA.options` inside `window.render()` so clicking variants under the live screen (or triggering the `cycle_style` knob action) updates in place without reloading the tab.
7. **Interactive & stateful pages (zero backend code)**: declare `<meta name="neos75:actions" content='[{"id":"...","label":"...","triggers":[...]}]'>` to expose buttons directly under the desktop preview and bind the 8 reserved Screen Action triggers (`screen:primary|secondary|prev|next|up|down|left|right`). Add `data-feeds="state:my_app" data-control="state:my_app"` on `<body>` so matched actions automatically persist in the background `StateStoreProvider` (`set`, `patch`, `increment`, `decrement`, `toggle`, `cycle`, `start_countdown`, `stop_countdown`, `reset`, `clear`; supports `daily_reset` & `countdown` background wake rules, strictly cycle-scoped so removing the page from the knob cycle immediately kills its tab and background rules until re-added):
   ```html
   <meta name="neos75:actions" content='[
     {"id":"increment","label":"+1 喝水","triggers":["screen:primary","knob:screen_press"]},
     {"id":"decrement","label":"−1","triggers":["screen:prev"]},
     {"id":"reset","label":"清零","triggers":["screen:secondary"]}
   ]'>
   <body data-status="off" data-feeds="state:my_app" data-control="state:my_app">
   <!-- In window.render(): const st = widgetFeed("state:my_app")?.data || {}; -->
   ```
   Pages without `data-control` receive matched triggers in `DATA.frame.actions` (`[{action, trigger}]`) while active.
8. **Visual style**: default to the official Néos aesthetic unless the user asks for another style — build on `../official/jpg/` artwork and `../neos/neos.css` (`MiSans`, weights 200–400, classes `pill`, `track`, `big`, `lbl`, `dim`, `strip`, `chrome-text`), thin white typography, `#131419` hairline pills (`#3a3a3d`), and polished-metal hairlines. Read `neos_dir/*.html` for real examples before inventing styles; avoid generic neon/AI-slop gradients.
9. **Live Hot-Reload**: editing any `.html` file that is already in the active knob cycle **automatically reloads on the live screen within ~1 s** — no `restart` needed!

### 2.4 Check, edge-test & iterate offline (Works in Release too!)

`neos75ctl check` runs directly on system Chrome/Edge over DevTools CDP (no Playwright required, works identically in the installed Release app):

```bash
neos75ctl check my_page -o my_page.png --json
neos75ctl check my_page -o my_page_idle.png --data '{"has_media":false,"playing":false,"title":"","artist":"","temp":null}' --json
neos75ctl check "my_page?label=GPU" -o my_page_edge.png --data '{"cpu":100,"net":128.6,"title":"超长中文歌名测试测试测试"}' --json
```

Check validates: uncaught JS exceptions, failed resource/network loads, broken `<img>` tags, invalid `neos75:options` JSON, missing `neos75Update`, content overflow beyond 480x360, font loading, and `update_ms`. **Read the generated PNGs** across both populated and idle/extreme `--data` inputs to make sure the layout stays balanced and clean.

### 2.5 Deploy, preview on screen & delete

```bash
neos75ctl pages add my_page --json                  # append to knob cycle (or --at 8, or pages replace 8 my_page)
neos75ctl knob next --json                          # turn screen knob until status -> runner.page is my_page
neos75ctl screenshot -o live.jpg --json             # verify the live rendered frame on the screen
neos75ctl custom delete my_page --json              # delete custom_dir/my_page.html (add --force if still in cycle)
```

---

## 3. Manage the Screen Knob Pages

Use the displayed page number or entry/widget name. Check `neos75ctl pages --json` for the current
`position` and `label` before editing. Up to 8 host pages are numbered 7–14 by default, or 1–8 when
skipping stock pages. The examples below use default numbering.

```bash
neos75ctl pages --json                                           # current list and displayed page numbers
neos75ctl pages set neos_clock neos_system neos_player --json    # replace whole list (1..8)
neos75ctl pages add neos_weather --at 8 --json                   # built-ins also include neos_weather, neos_calendar, neos_meeting, neos_lyrics, neos_typing, neos_onair, neos_agent, neos_keymap, neos_network
neos75ctl pages replace 8 neos_hifi_clock --json                 # swap Page 8 in place
neos75ctl pages remove 9 --json                                  # remove by page number or name
neos75ctl pages move 10 7 --json                                 # move Page 10 to Page 7
neos75ctl pages options 9 src=D:/pic.jpg full=1 --json           # update query options; key= removes one
neos75ctl preview "neos_photo?src=D:/pic.jpg&full=1" -o p.png --json      # cached service preview
neos75ctl preview neos_hifi_meters -o p.png --offline --width 480 --json  # offline preview
```

---

## 4. PC-Side Knob Actions (`knobs`)

Two knobs (`screen`, `volume`), five gestures each (`cw`, `ccw`, `press`, `hold_cw`, `hold_ccw`).

```bash
neos75ctl knobs --json
neos75ctl knobs set screen.cw scroll_down --json
neos75ctl knobs set volume.press keys ctrl+shift+t --json
neos75ctl knobs set screen.hold_cw run "C:/Program Files/App/app.exe" --json
neos75ctl knobs reset screen.cw --json             # omit target to reset all
neos75ctl knobs off --json                         # or: on
```

Available actions include `default`, `none`, `page_next`, `page_prev`, `page_input`, `cycle_style`, `screen_primary`, `screen_secondary`, `screen_prev`, `screen_next`, `screen_up`, `screen_down`, `screen_left`, `screen_right`, `volume_up`, `volume_down`, `mute`, `play_pause`,
`media_next`, `media_prev`, `scroll_up|down|left|right`, `zoom_in|out`, `keys`, `run`.

Only foreground pages with `<body data-knob-input>` receive gestures the user explicitly maps to
`page_input` (交给当前页面). Preserve page navigation and never rebind gestures automatically.

---

## 5. Keyboard Hardware Configuration (VIA / Vial — `kb`)

Requires wired USB or 2.4G receiver (Bluetooth does not expose VIA) and a running `neos75d`.

```bash
# Inspect keyboard state, layout, keycodes, lighting effects, system items & battery
neos75ctl kb status --json                                       # layers, rows×cols, keymap, encoders, lighting, system, macros, tap_dances, layout, backup
neos75ctl kb catalog --section keycodes --search mute --json     # sections: keycodes | effects | system | knobs
neos75ctl kb battery --json

# Remap keys & firmware knobs (KEYCODE accepts hex 0x0004, decimal, names like Esc/Mute/LCD+/M1/TD1/MO(1), screen control keys screen:primary..right / 屏确认..屏→ (F16..F23, 0x6B..0x72), or combos like Ctrl+C)
neos75ctl kb key 0 3 1 A --json                                  # layer 0, row 3, col 1 -> A
neos75ctl kb knob 0 volume cw Vol+ --json                        # layer 0, volume|screen, cw|ccw|press
neos75ctl kb knob 1 screen press Calc --json
neos75ctl kb preset status --json                                # reversible Fn-layer preset for F16..F23 screen controls (also apply | restore [--force])

# RGB lighting (no args = show current)
neos75ctl kb lighting --json
neos75ctl kb lighting brightness=180 effect=6 speed=128 hue=140 saturation=255 --json

# Keyboard system / performance settings (no args = show all with labels & values)
# Aliases: os (5), interval (1), debounce (2), sleep (7, 1-60 min), wake (9), sync (4)
neos75ctl kb system --json
neos75ctl kb system sleep 15 --json

# Macros (16 slots, index 0..15; keycode M1..M16 = 0x7700+index)
neos75ctl kb macros show --json
neos75ctl kb macros set 0 '[{"type":"text","text":"hello"},{"type":"delay","ms":50},{"type":"tap","code":40}]' --json
neos75ctl kb macros clear 0 --json                               # or: set-all @macros.json

# Advanced keys / Tap Dance (4 slots, index 0..3; keycode TD1..TD4 = 0x5700+index)
neos75ctl kb tapdance show --json
neos75ctl kb tapdance set 0 tap=Esc hold=LCtrl double_tap=Caps term=200 --json
neos75ctl kb tapdance clear 0 --json

# Local display labels & backup restore
neos75ctl kb label macros 0 "问候语" --json                       # omit name to clear label
neos75ctl kb label tap_dances 0 "Esc/Ctrl" --json
neos75ctl kb restore --json                                      # restore everything from automatic backup
```

---

## 6. Service Control, Events & Direct HTTP API

```bash
neos75ctl start --json          # start screen rendering & open screen HID
neos75ctl stop --json           # stop rendering & release screen HID for other tools
neos75ctl restart --json
neos75ctl shutdown --json       # stop service cleanly
neos75ctl settings --json       # interval, quality, run_on_start, extra_dirs; set with key=value
neos75ctl events --count 5 --type page,knob,knob_action   # JSON lines stream
neos75ctl log --lines 40 --json
neos75ctl knob next --json      # next | prev (press: fake device only)
neos75ctl screen action toggle --json                                                                     # dispatch action ID or trigger (e.g. toggle, screen:primary) to active page
neos75ctl feed list --json                                                                                # inspect system, capability & external feed channels
neos75ctl feed push agent --source Codex --project Néos --state running --title "运行测试" --progress 60 --json
neos75ctl feed push status --mode meeting --sub "产品评审" --ttl 1800 --json                               # temporary neos_onair override (auto-reverts on expiry)
neos75ctl feed push custom:myfeed --json '{"temp":26,"label":"书房"}' --ttl 3600 --json                    # generic JSON push for custom pages (<body data-feeds="custom:myfeed">)
neos75ctl feed clear custom:myfeed --json                                                                 # also works for agent[:slug] and status[:slug]
neos75ctl state get my_app --json                                                                         # persisted page state store (state:my_app; also set|patch|clear)
neos75ctl state patch my_app '{"count":3}' --json
neos75ctl capability list --json                                                                          # weather, calendar, audio, lyrics, media_history, typing, timer, state
neos75ctl capability set weather city=上海 --json                                                          # calendar: source=auto|system|ics ics_url=... ics_path=...
neos75ctl capability set lyrics online=true lyrics_dir=/path/to/lrc --json
neos75ctl capability set media_history ttl_hours=168 max_items=8 --json                                    # ttl_hours: 0=permanent, 24|168|720; enabled=true|false
neos75ctl capability set typing enabled=true --json                                                       # opt-in keyless cadence stats only
neos75ctl capability set timer link_status=true --json                                                    # auto-link focus timer with status sign (also exposed as page option)
neos75ctl capability action timer toggle --json                                                           # invoke stateful capability action (timer: toggle|start|pause|reset|skip|inc|dec)
neos75ctl capability refresh weather --json
neos75ctl capability clear media_history --json                                                           # clear persisted history / cache for a capability
```

Built-in capability, stateful runtime & feed platform:
- `GET /api/capabilities`, `PUT /api/capabilities/{name}`, `POST /api/capabilities/{name}/refresh`, `POST /api/capabilities/{name}/clear`, `POST /api/capabilities/{name}/action` manage built-in providers (`weather`, `calendar`, `audio`, `lyrics`, `media_history`, `typing`, `timer`, `state`) with demand-driven lifecycle and 0%-idle-CPU background wake scheduling.
- `POST /api/screen/action` (`{"action": ...}` or `{"trigger": ...}`) dispatches UI/CLI/hardware `screen:*` slot triggers (`F16`–`F23`) to the foreground page's `data-control` capability or `DATA.frame.actions`.
- `GET /api/keyboard/via/screen-preset` and `POST /api/keyboard/via/screen-preset/{apply,restore}` safely fill idle `Fn` layer combos (`Fn+圆键`, `Fn+屏幕旋钮`, `Fn+Home/End/,/.`) with `F16`–`F23` without overwriting custom bindings, and restore them cleanly.
- `GET/PUT/PATCH/DELETE /api/widget/state/{ns}` (header `X-Neos75-Token` required, 16 KiB max, depth <= 6, max 32 namespaces) persists generic page state with optional `daily_reset` / `countdown` background rules.
- `PUT/DELETE /api/widget/feeds/{channel}` (header `X-Neos75-Token` required) accepts `agent[:slug]`, `status[:slug]`, and generic JSON `custom:<slug>` (16 KiB max, depth <= 6, optional TTL).
- Custom HTML pages can subscribe to `traffic`, `weather*`, `timer`, `state:*`, `status*`, and `custom:*` by default (`data-feeds="state:my_app" data-control="state:my_app"` -> `widgetFeed("state:my_app")?.data`). Sensitive topics (`keymap`, `calendar`, `audio`, `lyrics`, `media_history`, `typing`, `agent*`) require explicit `settings.feed_grants` (e.g. `data-feeds="media_history"` -> `widgetFeed("media_history")?.items`).

For page plugins read the [plugin guide](../../../docs/PAGE_PLUGINS.md). Use the CLI path from the desktop prompt for both `screenctl` and its legacy alias.

1. Discover existing contracts with `screenctl capability list --json`. Inspect fields and implementations with `capability describe media.lyrics@1 --json` and `capability providers media.lyrics --json`. Reuse existing services where possible.
2. Create a new working folder with `screenctl plugin new ./myclock --template page --json`. Add `--template provider` for a service, or omit both flags to generate both. These are composable starters. List pages and services independently, omitting empty arrays. When multiple local services match, let the user select the source. In `plugin.json` declare versioned `requires`, `optional` and `provides`. Use `screen:*` metadata and `window.screenUpdate(frame)`. For Python use `apply(ctx)` with `ctx.every`, `ctx.publish`, `ctx.on_action` and `ctx.on_stop`.
3. Validate offline with `screenctl plugin check ./myclock --json`. When installation is requested, run `screenctl plugin install ./myclock --json`. Direct users to 插件 for launch consent and 数据源 for cross-plugin bindings. Never forge consent receipts, edit grants or embed service credentials.
4. Inspect `screenctl plugin dependencies myclock --json`, `plugin list --json` and `plugin logs myclock --json`. Use `bundled` for installation origin and `verified` for integrity. Only exact approved package bytes can use `provider` or `host`. Use `runtime: "python"` for new services regardless of distribution. On-demand providers report `enabled`. Wait for authorized workers to reach `running` and use `host.diagnostic` on failure. For already approved code use `screenctl plugin restart myclock --json`.

For scripts or custom integrations talking directly to `127.0.0.1:47575` (`X-Neos75-Token` from `service.json`), see [API.md](../../../sdk/src/neos75screen/service/API.md).
