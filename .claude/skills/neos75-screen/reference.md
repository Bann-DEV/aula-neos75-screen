# Writing Neos75 Custom Screen Pages: Reference

## 1. Live Data Contract (`DATA`, from `../widgets/data.js`)

The runner calls `window.neos75Update(data)` on every frame; `data.js` merges it into `DATA`, derives local
wall-clock fields from `now`, and invokes `window.render()`. Before the first update (and during previews),
`DATA` contains realistic sample values; most can be overridden via URL query parameters or `neos75ctl check --data '{...}'`.

| field | type / example | notes |
|---|---|---|
| `now` | `1762560000000` (ms epoch) | local time fields below are derived from this |
| `time` / `hms` | `"10:42:18"` / `[10, 42, 18]` | 24-hour local time |
| `weekday`, `day`, `month`, `year` | `"Saturday"`, `"07"`, `"November"`, `"2026"` | English names (`WEEKDAYS`, `MONTHS` arrays exist in `data.js`) |
| `next`, `nextAt` | `"Week 45"`, `"Day 312 of 2026"` | live ISO week & day-of-year (overridable in previews) |
| `cpu`, `gpu`, `mem`, `disk` | `0..100` (numbers) | system usage percentages |
| `temp` | `58` or `null` | GPU temperature °C (`null` if unavailable — guard before formatting!) |
| `net` | `12.4` (number) | download speed MB/s |
| `title`, `artist`, `album`, `app` | strings | active media session (Windows SMTC / macOS MediaRemote or Apple Events; empty/false when idle) |
| `playing`, `has_media` | booleans | media playback state |
| `pos`, `dur` | seconds (numbers) | track position & duration (`mmss(s)` helper formats `M:SS`) |
| `artwork`, `artwork_id`, `artwork_color` | strings | normalized 240px-max JPEG `data:` URI (delivered only when `artwork_id` changes), short hash, and extracted accent hex color (use `widgetDOM.image(img, DATA.artwork)` so frames wait for `img.decode()`) |
| `options` | `Record<string, string>` | current page query options, updated live via `window.neos75SetOptions(opts)` on `<body data-live-options>` pages |
| `lvl_l`, `lvl_r` | `0..1` (numbers) | live output peak levels — **requires `<body data-audio>`** |
| `spec` | `number[24]` (`0..1`) | 24-band audio FFT spectrum — **requires `<body data-audio>`** |
| `kb_battery` | `0..100` or `null` | keyboard battery (`null` = not reported yet) |
| `kb_charging` | boolean | keyboard charging indicator |
| `kb_link` | `1..3` BT, `4` 2.4G, `5` wired | active keyboard connection |
| `page_label` | `"Page 9"` | slot label assigned by the runner in the knob cycle |
| `frame` | `{active: true, dt_ms, inputs: [{knob, gesture}]}` | foreground update with elapsed milliseconds and any mapped gestures |

In `render()`, advance animation and consume inputs only when `DATA.frame?.active`. The first frame and
the first frame after resuming have `dt_ms: 0`. Cache updates have `active: false`. Previews and option
redraws may have `frame: null`. Draw the current state in all cases.

---

## 2. `<body>` Attributes & Lifecycle Directives

| attribute | values | effect |
|---|---|---|
| `data-fps="N"` | optional starting rate | set by `neos75ctl new --fps N` |
| `data-max-fps="N"` | optional upper limit | use the same value as `data-fps` for a fixed target |
| `data-preview-fields` | comma-separated top-level fields | refresh the device preview early when these change. Omit for track metadata, use an empty string for unrelated pages |
| `data-preview-feeds` | subscribed aliases | select early preview invalidation independently of live feed delivery and authorization |
| `data-watch` | comma-separated relative asset paths | include dynamically loaded files in tab reloads and preview invalidation |
| `data-media-editor` | `image` or `media` | use the standard source-file crop editor and its default options |
| `data-native-media` | `raster` | bypass HTML for the standard local raster template. Leave both media options unset for custom overlays |
| `data-knob-input` | boolean attribute | receive mapped gestures in `DATA.frame.inputs` while the page is active |
| `data-quality="N"` | `30..95` (default `88`) | per-page JPEG quality (higher for photos/gradients, lower for crisp flat text) |
| `data-audio` | boolean attribute | enables system loopback audio capture (`lvl_l`, `lvl_r`, `spec`) while this page is visible |
| `data-live-options` | boolean attribute | lets the runner hot-update `DATA.options` via `window.neos75SetOptions(opts)` without reloading the tab |
| `data-status="off"` | `"off"` | disables drawing the stock battery/connection status bar overlay in `status.js` |
| `data-pill="off"` or `"x,y"` | default `"21,20"` | hides or repositions the `Page N` pill drawn by `status.js` |

For asynchronous setup, assign a Promise to `window.neos75Ready` at load time (up to 3 seconds).
Use `widgetFrameMs(maxMs)` for elapsed foreground time and `widgetMemo(fn)` to reuse a pure drawing
calculation when its arguments are unchanged. Object arguments compare by identity.

With both FPS attributes omitted, live HTML pages start at 12 fps. The runner raises or lowers the rate
based on measured render time and how quickly the device acknowledges frames. The software ceiling
follows the firmware's 15 ms redraw interval. The LCD refresh rate is unmeasured.

Knob input also requires the user to explicitly map each gesture to `page_input` (交给当前页面).
Keep page navigation gestures available and never change bindings automatically.

---

## 3. Three Official Layouts & Pixel Coordinates

All custom pages in `custom_dir` resolve `../neos/`, `../widgets/`, `../official/jpg/`, and `../vendor/misans/`
identically to built-in Néos pages.

### A. Néos Left Strip (`--layout strip`, like stock Page 5)
- Left strip image: `<img class="strip" src="../official/jpg/page5_bg.jpg">` -> `x: 19..101, y: 18..339` (`82x321`).
- Page pill sits automatically at `(21, 20)` (`80x25`).
- Safe content canvas: **`x: 130..460, y: 20..340`** (`330x320`).
- Use `<body data-status="off">`.

```html
<!doctype html>
<html><head><meta charset="utf-8">
<meta name="neos75:title" content="系统卡片">
<meta name="neos75:description" content="自定义 Néos 左侧装饰条页面">
<meta name="neos75:options" content='[{"key":"label","type":"text","label":"标题","default":"CPU"}]'>
<link rel="stylesheet" href="../neos/neos.css">
</head>
<body data-status="off">
<img class="strip" src="../official/jpg/page5_bg.jpg">
<div class="abs big" style="left:134px;top:116px;font-size:96px" id="v">--</div>
<script src="../widgets/data.js"></script>
<script>
const OPT = new URLSearchParams(location.search);
window.render = () => { widgetDOM.text(v, `${Math.round(DATA.cpu)}%`); };
render();
</script>
<script src="../neos/status.js"></script></body></html>
```

### B. Néos Full Stock Background (`--layout full`, `page1_bg.jpg`..`page6_bg.jpg`)
- Background: `<img class="bg" src="../official/jpg/page1_bg.jpg">` (`480x360`).
- Keeps live stock status bar (drawn automatically by `status.js`):
  - Page pill: `(21, 20)` `80x25`
  - Charging dot: `(195, 55)` `8x8` (grey -> green `#80ff2b`)
  - Battery `%`: `(238, 50)` `56x19`
  - Link dots (BT / wired / 2.4G): `(350, 55)`, `(385, 55)`, `(432, 55)` (grey -> red `#ff0000`)
- Safe content area below status bar: **`x: 24..456, y: 92..342`** (`432x250`).

### C. Full-Bleed Blank Canvas (`--layout blank`)
- `<body data-status="off" data-pill="off">` — full `480x360` black canvas (`#000`), ideal for full-bleed photos,
  custom artwork, Canvas 2D / SVG gauges, cassette/retro skins, or pixel-art dashboards.
- Remove `data-pill="off"` (or set `data-pill="21,20"` / custom coords) if you want the page number pill shown.

---

## 4. `../neos/neos.css` Utility Classes & Official Artwork

- **Typography**: `MiSans` (bundled locally in `../vendor/misans/Normal/`, thin weights `200–400`). Prefer local fonts so pages render consistently offline.
- **Classes**:
  - `.bg` (`480x360` absolute background), `.strip` (`82x321` left strip at `19,18`), `.abs` (`position: absolute`)
  - `.big` (weight 200, `tabular-nums`, tight line-height — ideal for big numbers & clocks)
  - `.lbl` (`12px`, `#9a9a9a`), `.dim` (`#8c8c8c`)
  - `.pill` (hairline rounded pill: `height: 22px`, `#161616` fill, `rgba(255,255,255,.42)` border)
  - `.track` + `<i>` + `<b>` (2 px polished-metal hairline progress bar with chrome knob)
  - `.chrome-text` (metallic silver gradient text fill)
- **Official artwork** in `../official/jpg/`: `page1_bg.jpg`..`page6_bg.jpg`, `sg25.jpg` (chrome ring), etc.
  Check existing built-in pages in `neos_dir` (`neos_clock.html`, `neos_hifi_player.html`, `neos_photo.html`,
  `neos_nixie.html`, `neos_cassette.html`) for reference patterns.

---

## 5. App-Configurable Options Schema (`neos75:options`)

Declare options in `<head>` as valid JSON so the desktop app automatically builds an interactive form and live
preview drawer:

```html
<meta name="neos75:title" content="自定义看板">
<meta name="neos75:description" content="支持标题、配色、图片和开关选项">
<meta name="neos75:category" content="system">
<meta name="neos75:credits" content='[{"label":"灵感来源","text":"你的署名或致谢","url":"https://example.com"}]'>
<meta name="neos75:options" content='[
  {"key":"title","type":"text","label":"标题","default":"STATUS"},
  {"key":"warn","type":"number","label":"高温阈值 (°C)","default":75},
  {"key":"bg","type":"file","label":"背景图","accept":["jpg","jpeg","png","webp","gif"]},
  {"key":"mode","type":"select","label":"显示模式","quick":true,"default":"compact","choices":[["compact","紧凑"],["detail","详细"]]},
  {"key":"show_sec","type":"bool","label":"显示秒数","on":"1","off":"","default":false}
]'>
<meta name="neos75:variants" content='[
  {"label":"紧凑极简","options":{"mode":"compact","show_sec":""}},
  {"label":"详细秒表","options":{"mode":"detail","show_sec":"1"}}
]'>
```

- Mark a `select` / `bool` option with `"quick": true`, or define multi-key presets in `neos75:variants`, to surface a one-click variant switcher directly below the desktop app's live screen (and support the `cycle_style` knob action).
- Give independent features separate options. Each combination in `neos75:variants` should specify all the keys it controls. To preserve old links when splitting one option, add an `aliases` map to that option, e.g. `"aliases":{"stamp":{"cover":"1","tint":"0"}}`. The catalog and `data.js` expand old values, keeping explicit values of sibling options.
- Read options inside `window.render()` via `DATA.options` (with `<body data-live-options>`) so style changes apply in place without tab reload:
  ```js
  const mode = DATA.options.mode || "compact";
  const showSec = DATA.options.show_sec === "1";
  ```
- For `file` options (like a user-selected local image `D:/pictures/a.jpg`), convert paths safely to a `file://` URL before setting `img.src`:
  ```js
  const fileUrl = p => !p ? "" : (/^(https?:|file:|data:)/i.test(p) ? p : "file:///" + encodeURI(p.replace(/\\/g, "/")).replace(/#/g, "%23").replace(/\?/g, "%3F"));
  ```

---

## 6. Layout, Data & Performance Tips

- **Keep layout steady across live data**: Dynamic text can be empty (`""`), very long, or switch between Latin and CJK metrics, and live numbers change digit count (`0%` -> `100%`, `0.0` -> `123.4`). Give text slots explicit bounds/line-height (or independent positioning) so an empty line doesn't collapse and pull adjacent visuals out of place, and use fixed column widths + `font-variant-numeric: tabular-nums` where numbers shouldn't nudge neighboring columns. (Tip: if a recessed frame has moving children touching its edges, put inner bezel shadows on a `::after` overlay so children don't paint over the parent's `inset` shadow.)
- **Design for idle and partial data**: Default previews populate full sample data, whereas live sessions often have `!DATA.has_media` (remember to reset progress/time/artist together rather than checking `DATA.dur` alone), `artist: ""`, `dur: 0`, or `null` sensors (`DATA.temp == null` — note `Math.round(null)` is `0`; `DATA.kb_battery == null`).
- **Keep backgrounds steady** so region updates can send just the changed 16x16 tiles. Use `widgetDOM.text / style / attr / markup` in `../widgets/data.js` to skip redundant DOM writes.
- **Local `file://` & offline friendliness**: Pages load via `file://` URLs (avoid `fetch()` to local files due to CORS; use `<img>`, `<script>`, Canvas 2D, SVG, inline data, or `localStorage`). Prefer bundled or local `.woff2` fonts over remote CDNs so typography doesn't depend on network conditions, unless the user explicitly asks for online content.
- **Live hot-reload**: Saving edits to a `.html` file currently in the knob cycle automatically reloads its tab in `neos75d` within ~1 s — no `restart` required.

---

## 7. Verification Checklist (`neos75ctl check`)

1. Run `neos75ctl check NAME -o shot.png --json`, and also check contrasting `--data` states relevant to your page (e.g. idle/empty `{"has_media":false,"playing":false,"title":"","artist":"","temp":null}` and extreme/CJK values `{"cpu":100,"net":128.6,"title":"非常长的中文标题测试"}`).
2. Confirm `"ok": true`, empty `"problems"`, and review any `"warnings"` & `"console"` output.
3. **Inspect the rendered PNGs visually**:
   - Everything fits cleanly inside 480x360, and structural elements stay well-aligned between populated, idle, and edge-case data.
   - No unintended overlap with the `Page N` pill (`21,20 80x25`) or status bar (`y < 88` on `full` layout).
   - `data-audio` is present if reading `spec` / `lvl_l` / `lvl_r`; `status.js` is loaded **after** the page's `<script>`.
   - Leave FPS attributes and `data-quality` unset unless the page needs a specific rate or JPEG quality.
