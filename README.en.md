# AULA Neos75 Screen

[![License: GPL-3.0](https://img.shields.io/badge/License-GPL--3.0--only-blue.svg)](LICENSE)
[![Release](https://img.shields.io/github/v/release/Tsukumi233/aula-neos75-screen?label=Release)](https://github.com/Tsukumi233/aula-neos75-screen/releases/latest)
[![Platform: Windows / macOS](https://img.shields.io/badge/Platform-Windows%20%7C%20macOS-0078D6.svg)](#platform-support)
[![Website](https://img.shields.io/badge/Website-keyboard.hotaron.top-2c96ff.svg)](https://keyboard.hotaron.top/)
[![China Mirror](https://img.shields.io/badge/China%20Mirror-maozi.io-169c46.svg)](https://neos75screen-10l3j49z.maozi.io/)

[中文](README.md) | **English**

Open-source desktop control software for the **AULA Neos75** mechanical keyboard (open-source **Aula Hub** alternative for Windows & macOS): live 480×360 custom HTML screen pages and complete 1:1 physical VIA / Vial keyboard configuration.

[![AULA Neos75 Screen — Open-source desktop app and live 480×360 custom screen preview](docs/assets/social-preview.jpg)](https://keyboard.hotaron.top/)

- **Live Custom Screen**: Clocks, system monitors, 24-band audio spectrum, cassette deck, nixie tubes, and image/GIF/video pages inside the screen knob's **Page 7–14** cycle—running purely in RAM with zero daily flash wear.
- **Full Keyboard Control**: 1:1 physical VIA / Vial keymap editor, dual knobs (keyboard + PC gestures), 16 macros, 4 tap-dance keys, 44 RGB effects, automatic backup, and all 4 official hardware colorway themes.
- **Built for AI Agents**: Local HTTP/SSE API, one-click Skill prompt, and `neos75ctl --json` CLI so Claude Code, Codex, or Cursor can author, check, and hot-reload custom screen pages.

---

## Quick Start

No Python or Node.js required for end users.

### 1. Download & Install

- **Official Site**: https://keyboard.hotaron.top/
- **China Accelerated Site**: https://neos75screen-10l3j49z.maozi.io/
- **Alternative Downloads**: [**Baidu Netdisk**](https://pan.baidu.com/s/1ki_WR2AyOboMhMaExLJwYQ?pwd=vc84) (code `vc84`) · [**GitHub Releases**](https://github.com/Tsukumi233/aula-neos75-screen/releases/latest)

Installers:

- **Windows 10 / 11 (x64 & ARM64)**: Run `Neos75Screen-Setup-<version>-{x64,arm64}.exe` (per-user install, no admin required; click **More info → Run anyway** if SmartScreen prompts).
- **macOS (Apple Silicon arm64 & Intel x64)**: Open `Neos75Screen-<version>-{arm64,x64}.dmg` and drag `Neos75Screen.app` into **Applications**. On first launch (ad-hoc signed), run once:
  ```bash
  xattr -cr /Applications/Neos75Screen.app
  ```

> **Auto-Update**: Prefers GitHub by default and automatically falls back to `keyboard.hotaron.top` when GitHub is unreachable. Update source and Beta channel are configurable in **Settings → Updates & About**.

### 2. Plug In & Configure Keyboard (No Firmware Change)

Connect via **USB or 2.4G receiver** (Bluetooth does not expose VIA) to configure keys, knobs, macros, tap dance, RGB lighting, and performance settings right away. Your first read automatically saves `keyboard_backup.json` for one-click restore.

### 3. Unlock Live Screen Pages (Optional)

Skip this step if you only need keyboard configuration. To display live custom pages on the screen:

1. Connect over **USB** and close Aula Hub;
2. Open **Screen Firmware** in the sidebar and click **One-Click Flash Realtime Firmware**.

Windows uses its built-in WinUSB and HID drivers. Approve the administrator prompt if a driver change is needed. No USB device selection is required.

If the screen is missing, close Aula Hub, connect one keyboard via USB and choose **Screen Firmware → One-click Rescue**. Rescue checks the driver and waits for startup. It requests confirmation before any firmware write.

The installer bundles offline patches. Before writing, it takes a verified full read-only backup, checks the stock build signature, and writes only the App region (bootloader and config remain untouched). Stock Pages 1–6 stay intact, and you can select **Restore Stock Firmware** in the advanced rescue options for a supported build.

<details>
<summary>Optional PowerShell one-liner (Windows, requires Python 3.10+)</summary>

```powershell
# Flash realtime screen firmware
irm https://raw.githubusercontent.com/Tsukumi233/aula-neos75-screen/main/tools/bootstrap_patch.ps1 | iex

# Restore stock firmware
& ([scriptblock]::Create((irm https://raw.githubusercontent.com/Tsukumi233/aula-neos75-screen/main/tools/bootstrap_patch.ps1))) --restore
```

</details>

### 4. Customize Pages & Use AI Agents

- Reorder pages or drop images, GIFs, videos, and 480×360 HTML files into **Screen Pages** for ~1 s live reload (or upload media permanently to offline stock **Page 5**).
- Click **Copy Prompt** under **AI Agent** and paste into Claude Code, Codex, or Cursor to scaffold, check, and hot-reload custom pages or configure the keyboard via `neos75ctl`.

---

## Built-In Pages

By default, the screen knob cycles through these pages after the six stock pages. Saved selections keep their pages and order.

| Page | Widget | Default appearance |
|---|---|---|
| Page 7 | Cassette `neos_cassette` | The stripe and reels pick up colors from the album cover |
| Page 8 | Hi-Fi Player `neos_hifi_player` | Album art and a live 24-band audio spectrum |
| Page 9 | Now Playing `neos_player` | A record spins partly outside its sleeve during playback, with the keyboard status bar visible |
| Page 10 | Immersive Cover `neos_cover` | Cover Flow showing current and recent sleeves against a background tinted by the artwork |
| Page 11 | Hi-Fi Meters `neos_hifi_meters` | Analog CPU and GPU meters and four system faders |

Music pages show system artwork first and replace it when a sharper copy is available. For NetEase Cloud Music, macOS matches the thumbnail against the player's local cache. Windows reads the album image URL from the player log and requests the cover from NetEase over HTTPS. The system cover stays visible if the lookup fails.

The library also includes an analog dial (`neos_hifi_clock`), a digital clock (`neos_nixie`), the stock-style clock and system monitor (`neos_clock`, `neos_system`), and a local image, GIF and video player (`neos_media`).

**Pip-Boy 3000** (`neos_pipboy`), contributed by **coolmanman**, is in the System & Keyboard category. Use the previous and next screen actions to switch between system stats, the clock and a music visualizer. The primary action cycles through green, amber and blue. You can also choose a local animation to replace the walking character.

[Focus timer, stereo peak meters, world clock and a status sign](design/neos/README.md) are optional. Immersive Cover also offers a centered sleeve and turntable view. The default rotation stays the same.

By streaming only changed 16×16 tiles with an in-RAM page cache, small animations reach **~47 FPS**, 24-band audio spectrum **~13–17 FPS**, and page switching takes **~5 ms**.

---

## Platform Support

| Feature | Windows 10 / 11 (x64 & ARM64) | macOS (Apple Silicon & Intel) |
|---|---|---|
| Keyboard VIA / Vial Config (Wired & 2.4G) | ✅ | ✅ |
| Live 480×360 Screen & Custom HTML | ✅ Built-in renderer | ✅ Built-in renderer |
| System Telemetry | ✅ CPU / GPU / RAM / Temp / Disk / Net | ✅ CPU / GPU / RAM / Disk / Net / Thermal |
| Media & 24-Band Audio Spectrum | ✅ WASAPI loopback | ✅ Optional "system media" reads every player; Apple Music / Spotify by default; 14.2+ Core Audio Tap |
| PC-Side Dual-Knob Gestures | ✅ | ✅ Including reversible VIA enhanced mode |
| One-Click Flash & Lossless Stock Restore | ✅ Windows inbox drivers | ✅ Native driver-free USB DFU |

> On macOS, live screen pages, VIA remapping, and USB DFU need no privacy grants. Optional permissions for spectrum, media, and knob listeners are shown in **Settings → macOS Permissions**.
> Media comes from Apple Music / Spotify through automation. The same panel offers an optional **system media** switch: one click reads every player's track and position, can be removed at any time, and leaves the default fallback untouched while disabled.

---

## Firmware Safety & Supported Builds

> [!WARNING]
> **This repository does NOT include or distribute any vendor firmware binaries or official UI artwork.** Keep your read-only stock backup safe.

- **Allow-list guards**: Every screen HID packet passes [`guard.py`](sdk/src/neos75screen/guard.py) and every keyboard packet passes `SafeApi` in [`via.py`](sdk/src/neos75screen/via.py), blocking erase/reboot/unauthorized commands.
- **Safe rejection**: Unknown stock builds abort safely after read-only backup. Open a [firmware support issue](.github/ISSUE_TEMPLATE/firmware_support.md) to request a new build.

<details>
<summary>Supported stock firmware builds & technical docs</summary>

| Source | Stock Build String | App SHA-256 (`0x8000..0x7EFFF`) | Status |
|---|---|---|---|
| Factory pre-installed | `V1.0.3 Sep  6 2026 23:18:16` | `66679ff2cb06ab5a5e47673f679e14e68bf2082fb6401b3808ca58d7f2e1a40c` | ✅ Hardware-verified |
| Aula Hub cloud (ID 420) | `V1.0.3 Sep  6 2026 20:47:09` | `74f2fa47a76206526ade19dc66c398fa18dbfecf779c008b4470cf63706a726b` | ✅ Unicorn-verified |

Technical docs: [`firmware/README.md`](firmware/README.md) · [`docs/PROTOCOL.md`](docs/PROTOCOL.md) · [`docs/DESIGN.md`](docs/DESIGN.md) · [`docs/FIRMWARE.md`](docs/FIRMWARE.md) · [`sdk/README.md`](sdk/README.md) · [`API.md`](sdk/src/neos75screen/service/API.md) · [`SKILL.md`](.claude/skills/neos75-screen/SKILL.md)

</details>

---

## FAQ

<details>
<summary>Does AULA Neos75 Screen work on macOS and replace Aula Hub?</summary>

Yes. It supports Windows 10 / 11 (x64 & ARM64) and macOS (Apple Silicon & Intel), providing an open-source replacement for Aula Hub covering VIA / Vial keymaps, dual knobs, macros, tap dance, RGB lighting, and live 480×360 screen pages. Close Aula Hub before flashing screen firmware.

</details>

<details>
<summary>Is the live screen firmware safe? Does it wear out flash memory?</summary>

Live frames stream purely into RAM with zero daily flash writes, and stock Pages 1–6 remain untouched. Before flashing, the app takes a verified full read-only backup and checks the stock build signature; you can choose a verified backup in the advanced rescue options.

</details>

<details>
<summary>Which features work over USB, 2.4G wireless, and Bluetooth?</summary>

Both USB wired and 2.4G receiver modes support VIA / Vial key remapping, macros, dual knobs, and RGB lighting (Bluetooth does not expose VIA). Live 480×360 screen streaming and firmware flashing require a USB cable connection.

</details>

---

## Developers: Run & Build from Source

**Windows (Python 3.10+ & Node.js LTS)**

```powershell
powershell -ExecutionPolicy Bypass -File setup.ps1
.\Neos75.cmd                                # real keyboard
npm --prefix app run fake                   # simulated screen & keyboard
sdk\.venv\Scripts\python tools\ci_check.py  # local CI & tests
sdk\.venv\Scripts\python tools\build_app.py # build Windows installer
```

**macOS (Apple Silicon, Xcode Command Line Tools; uv for packaging)**

```bash
./setup.sh --skip-device
npm --prefix app start                      # real keyboard
npm --prefix app run fake                   # simulated devices
sdk/.venv/bin/python tools/ci_check.py      # local CI & tests
sdk/.venv/bin/python tools/build_app.py --prebuilt-dir /path/to/prebuilt
```

---

## Acknowledgments & Inspiration

- **Designer MSH**: Thanks for the original AULA Neos75 stock screen artwork used as the visual foundation for `neos_clock`, `neos_system`, `neos_player`, `neos_hifi_clock`, `neos_hifi_meters`, `neos_hifi_player`, `neos_nixie`, `neos_media`, and `neos_photo`.
- **Community Member coolmanman**: Thanks for inspiring the extended screen pages (Focus Timer, Stereo Peak Meters, World Clock, Status Sign, Network Scope, Agent Tasks & Quota, Weather, Calendar, Meeting Status, Keymap Reference, Synced Lyrics, Typing Pace, Cyber Aquarium, Matrix Rain) and the Cover Flow view for Immersive Cover.
- **Open-Source Authors (MIT)**: [Tom Hazledine](https://codepen.io/tomhazledine/pen/RwxeVw) (CSS Cassette), [Paul Noble](https://codepen.io/paulnoble/pen/gbPGMZZ) (CSS Clock), [J Lopes](https://codepen.io/offeringofpie/pen/ogveLjq) (Skeuomorphic boombox), [K Rajtilak](https://github.com/rajtilak-2020/nixie-tube-clock) (nixie-tube-clock), and [Jordan Eldredge et al.](https://github.com/captbaritone/webamp) (Webamp). See [`design/SOURCES.md`](design/SOURCES.md) for full asset and font attributions.

---

## License & Disclaimer

- [`CONTRIBUTING.md`](CONTRIBUTING.md) · [`SECURITY.md`](SECURITY.md) · [`CHANGELOG.md`](CHANGELOG.md) · [`design/SOURCES.md`](design/SOURCES.md)
- Independent open-source project under **[GNU General Public License v3.0 (GPL-3.0-only)](LICENSE)**; not affiliated with or endorsed by AULA.
