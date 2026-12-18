"""Build the Windows installer or macOS DMG and ZIP into app/dist.

The installed app carries everything it needs, so it runs without this repository, a Python install or
Node.js:

  resources/python/        Python (the official embeddable build, same version as sdk/.venv) with the SDK and
                           the widget dependencies (psutil, media info; audio spectrum uses stdlib WASAPI + FFT)
  resources/bundled-plugins/  portable plugin packages with their pages, services and assets
  resources/plugin-index.json  approved package digests for privileged host extensions
  resources/design/        shared scripts, design/custom, the official artwork
                           (design/official/jpg) and offline theme fonts (design/vendor)
  resources/sdk/tests/     fake_device.py (the demo mode's simulated screen)
  resources/skill/         the agent skill (.claude/skills/neos75-screen + API.md), for the app's "复制提示词"
  resources/build-info.json  version and build time

Pages are rendered in the system Chrome or Edge, driven over DevTools (sdk live/cdp.py; no Playwright).
The installer is per-user (no administrator rights), into %LOCALAPPDATA%\\Programs, with Start menu and
desktop shortcuts and an uninstaller; settings in %APPDATA%\\neos75screen are kept on uninstall.

The built installer bundles the official artwork unpacked locally (app/dist stays out of git).

Usage: sdk\\.venv\\Scripts\\python tools\\build_app.py [--stage-only | --smoke-only [DIR]]
"""
from __future__ import annotations

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import configparser
import datetime as dt
import gzip
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import tomllib
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "firmware"))
sys.path.insert(0, str(ROOT / "sdk" / "src"))
import make_patch

APP = ROOT / "app"
BUILD = APP / "build"
RES = BUILD / "resources"
CACHE = BUILD / "cache"
MAC = sys.platform == "darwin"
VENV_PY = ROOT / "sdk" / ".venv" / ("bin/python" if MAC else "Scripts/python.exe")
MAC_ARCHES = ("arm64", "x64")
WIN_ARCHES = ("x64", "arm64")
MAC_RUNTIMES = {
    "arm64": "cpython-3.12.13-macos-aarch64-none",
    "x64": "cpython-3.12.13-macos-x86_64-none",
}
MAC_RUNTIME = MAC_RUNTIMES["arm64"]  # legacy alias kept for backwards compatibility
WIN_EMBED_ARCH = {"x64": "amd64", "arm64": "arm64"}
PE_MACHINE = {"x64": 0x8664, "arm64": 0xAA64}
MACHO_ARCH = {"arm64": "arm64", "x64": "x86_64"}

# Official libusb 1.0.30 wheel (pure-Python wrapper bundling signed official Windows ARM64 libusb-1.0.dll)
LIBUSB_WHEEL_NAME = "libusb-1.0.30.post2-py3-none-any.whl"
LIBUSB_WHEEL_URL = (
    "https://files.pythonhosted.org/packages/fe/b0/"
    "778c036595889968c9f6c8fcf04067000a6aba0787603751ad75d618c6d2/"
    "libusb-1.0.30.post2-py3-none-any.whl"
)
LIBUSB_WHEEL_SHA256 = "479a796a6bc52b1c8e4bf03c70a043f60063501b0a9d8c24ac310b7beafc2b7c"

# Official qmk-via-api sdist + cargo-xwin binary for cross-compiling win_arm64 wheel when absent on PyPI
QMK_VIA_API_VERSION = "0.10.1"
QMK_VIA_API_SDIST_NAME = f"qmk_via_api-{QMK_VIA_API_VERSION}.tar.gz"
QMK_VIA_API_SDIST_URL = (
    "https://files.pythonhosted.org/packages/80/21/"
    "a7f039e4c401e9347088fd12f8f68bfc5238d834b3d2f33ead7a9780e6d0/"
    "qmk_via_api-0.10.1.tar.gz"
)
QMK_VIA_API_SDIST_SHA256 = "d92a6e5e4ecab0c9cb87a41adf0048c6eb5741068da1de80df3ba78888dad1d9"
CARGO_XWIN_WIN_NAME = "cargo-xwin-v0.24.2.windows-x64.zip"
CARGO_XWIN_WIN_URL = (
    "https://github.com/rust-cross/cargo-xwin/releases/download/v0.24.2/"
    "cargo-xwin-v0.24.2.windows-x64.zip"
)
CARGO_XWIN_WIN_SHA256 = "70d72b041bde89a63f9858247c74d20d9d7a443d3a3c0e3e1457491d9e12fc9a"

DESIGN = [  # (source under design/, ignored names)
    ("neos", ["*.html"]),
    ("widgets", ["_prof", "out", "src", "render.py", "*.html"]),
    ("custom", []),
    ("official/jpg", []),
    ("vendor/misans", []),
    ("vendor/fonts", []),
]
IMPORTS = ("neos75screen.service.server, neos75screen.live.runner, neos75screen.live.cdp, "
           "neos75screen.live._spectrum, neos75screen.live._artwork, hid, PIL, psutil, "
           "winrt.windows.media.control, winrt.windows.storage.streams, usb, libusb_package")
FLASHER_PACKAGES = ("pyusb==1.3.1", "libusb-package==1.0.30.0", "importlib_resources==7.1.0")
FLASHER_FILES = (
    ("firmware/make_patch.py", "flasher/firmware/make_patch.py"),
    ("firmware/runtime.c", "flasher/firmware/runtime.c"),
    ("firmware/runtime_legacy.c", "flasher/firmware/runtime_legacy.c"),
    ("firmware/runtime.ld", "flasher/firmware/runtime.ld"),
    ("firmware/hid_feature.h", "flasher/firmware/hid_feature.h"),
    ("firmware/dual_hid.h", "flasher/firmware/dual_hid.h"),
    ("tools/dfu_ops.py", "flasher/tools/dfu_ops.py"),
    ("tools/fw_bundle.py", "flasher/tools/fw_bundle.py"),
    ("tools/flash.py", "flasher/tools/flash.py"),
    ("tools/enter_dfu.py", "flasher/tools/enter_dfu.py"),
    ("tools/patch_screen.py", "flasher/tools/patch_screen.py"),
)
ZADIG_FILENAME = "zadig-2.9.exe"
ZADIG_URL = "https://github.com/pbatard/libwdi/releases/download/v1.5.1/zadig-2.9.exe"
ZADIG_SHA256 = "4ecaa95df3da3621486a043aef8b3050b8bafe7c901402871e816229ef82039b"
ZADIG_INI = (
    "# Pre-configured by Neos75Screen for offline DFU WinUSB driver setup\n"
    "[general]\n"
    "  advanced_mode = false\n"
    "  exit_on_success = true\n"
    "  log_level = 1\n"
    "\n"
    "[device]\n"
    "  list_all = true\n"
    "  include_hubs = false\n"
    "  trim_whitespaces = true\n"
    "\n"
    "[driver]\n"
    "  default_driver = 0\n"
)


SEMVER_RE = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-((?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*)"
    r"(?:\.(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*))*))?"
    r"(?:\+([0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*))?$"
)
SUPPORTED_PRERELEASE_CHANNELS = ("beta", "alpha")


def parse_semver(version: str) -> tuple[int, int, int, tuple[str, ...]]:
    m = SEMVER_RE.match(version.strip())
    if not m:
        raise ValueError(f"invalid SemVer version: {version!r}")
    pre = tuple(m.group(4).split(".")) if m.group(4) else ()
    return int(m.group(1)), int(m.group(2)), int(m.group(3)), pre


def prerelease_channel_name(version: str) -> str | None:
    _, _, _, pre = parse_semver(version)
    return pre[0] if pre else None


def is_prerelease_version(version: str) -> bool:
    return prerelease_channel_name(version) is not None


def normalize_arch(raw: str) -> str:
    value = raw.strip().lower()
    if value in ("x64", "amd64", "x86_64"):
        return "x64"
    if value in ("arm64", "aarch64"):
        return "arm64"
    raise ValueError(f"unsupported architecture: {raw!r} (expected x64 or arm64)")


def host_arch() -> str:
    return "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "x64"


def resolve_build_arches(raw: str | None, *, platform_name: str = sys.platform, stage_only: bool = False) -> tuple[str, ...]:
    supported = MAC_ARCHES if platform_name == "darwin" else WIN_ARCHES
    if not raw:
        if stage_only:
            return (host_arch(),)
        return supported
    cleaned = raw.strip().lower()
    if cleaned == "all":
        return supported
    arch = normalize_arch(cleaned)
    if arch not in supported:
        raise ValueError(f"architecture {arch!r} is not supported on {platform_name} (supported: {supported})")
    return (arch,)


def can_execute_target_arch(arch: str) -> bool:
    if arch == host_arch():
        return True
    if MAC and arch == "x64":
        try:
            proc = subprocess.run(["arch", "-x86_64", "/usr/bin/true"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return proc.returncode == 0
        except OSError:
            return False
    return False


def windows_installer_name(version: str, arch: str | None = "x64") -> str:
    if not arch:
        return f"Neos75Screen-Setup-{version}.exe"
    return f"Neos75Screen-Setup-{version}-{normalize_arch(arch)}.exe"


def unpacked_dir_for(dist_dir: Path, arch: str, *, mac: bool = MAC) -> Path:
    norm = normalize_arch(arch)
    if mac:
        folder = "mac-arm64" if norm == "arm64" else "mac"
        return dist_dir / folder / "Neos75Screen.app"
    folder = "win-arm64-unpacked" if norm == "arm64" else "win-unpacked"
    return dist_dir / folder


def expected_windows_release_assets(dist_dir: Path, version: str, arches: tuple[str, ...] | list[str] = WIN_ARCHES) -> list[Path]:
    ordered = tuple(dict.fromkeys(normalize_arch(a) for a in arches))
    assets: list[Path] = []
    for arch in ordered:
        exe_name = windows_installer_name(version, arch)
        assets.extend([
            dist_dir / exe_name,
            dist_dir / f"{exe_name}.blockmap",
        ])
    assets.append(dist_dir / "latest.yml")
    pre_name = prerelease_channel_name(version)
    if pre_name is not None:
        assets.append(dist_dir / f"{pre_name}.yml")
    return assets


def expected_mac_release_assets(dist_dir: Path, version: str, arches: tuple[str, ...] | list[str] = MAC_ARCHES) -> list[Path]:
    ordered = tuple(dict.fromkeys(normalize_arch(a) for a in arches))
    assets: list[Path] = []
    for arch in ordered:
        assets.extend([
            dist_dir / f"Neos75Screen-{version}-{arch}.dmg",
            dist_dir / f"Neos75Screen-{version}-{arch}.zip",
        ])
    return assets


def _pe_machine(path: Path) -> int | None:
    try:
        with path.open("rb") as fh:
            dos = fh.read(64)
            if len(dos) < 64 or dos[:2] != b"MZ":
                return None
            pe_off = struct.unpack_from("<I", dos, 60)[0]
            fh.seek(pe_off)
            hdr = fh.read(6)
            if len(hdr) < 6 or hdr[:4] != b"PE\x00\x00":
                return None
            return struct.unpack_from("<H", hdr, 4)[0]
    except OSError:
        return None


def _sdk_widget_requirements() -> list[str]:
    data = tomllib.loads((ROOT / "sdk" / "pyproject.toml").read_text(encoding="utf-8"))
    proj = data.get("project", {})
    deps = list(proj.get("dependencies", []))
    deps.extend(proj.get("optional-dependencies", {}).get("widgets", []))
    return deps


def _req_name(spec: str) -> str:
    return re.split(r"[<>=!;~\[\s]", spec.strip(), maxsplit=1)[0].lower().replace("_", "-")


_PRINT_LOCK = threading.Lock()
_DIST_LOCK = threading.Lock()
_CACHE_LOCKS_GUARD = threading.Lock()
_CACHE_LOCKS: dict[str, threading.Lock] = {}


def _cpu_jobs() -> int:
    return max(1, os.cpu_count() or 4)


def _cache_lock(key: str) -> threading.Lock:
    with _CACHE_LOCKS_GUARD:
        lock = _CACHE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _CACHE_LOCKS[key] = lock
        return lock


def step(text: str) -> None:
    with _PRINT_LOCK:
        print(f"\n== {text}", flush=True)


def run(cmd: list, **kw) -> None:
    with _PRINT_LOCK:
        print("   $", " ".join(str(c) for c in cmd), flush=True)
    subprocess.run([str(c) for c in cmd], check=True, **kw)


def _build_sdk_wheel(dest_dir: Path) -> Path | None:
    """Build the pure-Python `neos75screen` wheel once so parallel arch workers never race on sdk/build."""
    uv = shutil.which("uv")
    if not uv:
        return None
    dest_dir.mkdir(parents=True, exist_ok=True)
    for stale in dest_dir.glob("neos75screen-*.whl"):
        stale.unlink(missing_ok=True)
    run([uv, "build", "--wheel", "--out-dir", dest_dir, ROOT / "sdk"])
    wheels = sorted(dest_dir.glob("neos75screen-*.whl"), reverse=True)
    return wheels[0] if wheels else None


def venv_version() -> str:
    out = subprocess.run([str(VENV_PY), "-c", "import platform; print(platform.python_version())"],
                         check=True, capture_output=True, text=True)
    return out.stdout.strip()


def python_runtime(version: str, arch: str = "x64", res_dir: Path | None = None) -> None:
    norm = normalize_arch(arch)
    base = res_dir or RES
    embed_tag = WIN_EMBED_ARCH[norm]
    step(f"Python {version} ({norm} embeddable)")
    name = f"python-{version}-embed-{embed_tag}.zip"
    archive = CACHE / name
    with _cache_lock(name):
        if not archive.is_file():
            CACHE.mkdir(parents=True, exist_ok=True)
            url = f"https://www.python.org/ftp/python/{version}/{name}"
            print("   download", url, flush=True)
            tmp = archive.with_suffix(".part")
            with urllib.request.urlopen(url, timeout=60) as r, open(tmp, "wb") as f:
                shutil.copyfileobj(r, f)
            tmp.replace(archive)
    target = base / "python"
    with zipfile.ZipFile(archive) as z:
        z.extractall(target)
    # the ._pth file fixes sys.path: add site-packages and let `site` run
    pth = next(target.glob("python3*._pth"))
    lines = [ln for ln in pth.read_text().splitlines() if ln.strip() and ln.strip() != "#import site"]
    pth.write_text("\n".join([*lines, "Lib\\site-packages", "import site", ""]))
    py_exe = target / "python.exe"
    got_machine = _pe_machine(py_exe)
    if got_machine != PE_MACHINE[norm]:
        raise RuntimeError(f"unexpected PE machine 0x{got_machine or 0:04X} for {py_exe} (expected {norm})")


def mac_runtime(arch: str = "arm64", res_dir: Path | None = None, *, sdk_wheel: Path | None = None) -> None:
    norm = normalize_arch(arch)
    base = res_dir or RES
    runtime_name = MAC_RUNTIMES[norm]
    uv = shutil.which("uv")
    if not uv:
        sys.exit("uv is required to stage the standalone macOS Python")
    step(f"Python ({runtime_name})")
    with _cache_lock(runtime_name):
        if not (CACHE / runtime_name).is_dir():
            run([uv, "python", "install", "--install-dir", CACHE, "--no-bin", runtime_name])
    target = base / "python"
    shutil.copytree(CACHE / runtime_name, target, symlinks=True,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    python = target / "bin/python3"
    step(f"SDK and widget dependencies (macOS {norm})")
    sdk_target = str(sdk_wheel) if sdk_wheel is not None else str(ROOT / "sdk")
    if can_execute_target_arch(norm):
        packages = Path(subprocess.check_output(
            [python, "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"], text=True,
        ).strip())
        if not packages.is_relative_to(target):
            sys.exit(f"standalone interpreter resolved site-packages outside its bundle: {packages}")
        if sdk_wheel is not None:
            deps = [r for r in _sdk_widget_requirements() if "win32" not in r]
            run([uv, "pip", "install", "--python", python, "--target", packages, *deps, *FLASHER_PACKAGES, sdk_target])
        else:
            run([uv, "pip", "install", "--python", python, "--target", packages, f"{ROOT / 'sdk'}[widgets]", *FLASHER_PACKAGES])
    else:
        py_lib_dir = next((target / "lib").glob("python3.*"))
        packages = py_lib_dir / "site-packages"
        packages.mkdir(parents=True, exist_ok=True)
        py_mm = py_lib_dir.name.removeprefix("python")
        platform_tag = "x86_64-apple-darwin" if norm == "x64" else "aarch64-apple-darwin"
        deps = [r for r in _sdk_widget_requirements() if "win32" not in r]
        run([uv, "pip", "install", "--python-platform", platform_tag, "--python-version", py_mm,
             "--only-binary", ":all:", "--target", packages, *deps, *FLASHER_PACKAGES])
        run([uv, "pip", "install", "--no-deps", "--python-platform", platform_tag, "--python-version", py_mm,
             "--target", packages, sdk_target])
    # Console scripts contain build-time shebangs. The app and CLI use python3 -m.
    shutil.rmtree(packages / "bin", ignore_errors=True)
    _prune_site_packages(packages)
    for metadata in packages.glob("neos75screen-*.dist-info"):
        for name in ("direct_url.json", "uv_cache.json"):
            (metadata / name).unlink(missing_ok=True)
    for script in (target / "bin").iterdir():
        if script.resolve() != python.resolve():
            script.unlink()


def _prune_site_packages(target: Path) -> None:
    """Remove build-time, test, type-stub, and redundant bytecode files from bundled site-packages."""
    before = sum(f.stat().st_size for f in target.rglob("*") if f.is_file())
    for path in sorted(target.rglob("*"), reverse=True):
        if not path.exists():
            continue
        if path.is_dir():
            if path.name in ("__pycache__", "tests"):
                shutil.rmtree(path, ignore_errors=True)
        elif path.suffix.lower() in (".pyc", ".pyo", ".pyi"):
            path.unlink(missing_ok=True)
    after = sum(f.stat().st_size for f in target.rglob("*") if f.is_file())
    print(f"   pruned site-packages: {before / 1024 / 1024:.1f} -> {after / 1024 / 1024:.1f} MiB", flush=True)


def _verify_win_arm64_wheel(wheel_path: Path) -> None:
    with zipfile.ZipFile(wheel_path) as zf:
        pyds = [n for n in zf.namelist() if n.lower().endswith(".pyd")]
        if not pyds:
            raise RuntimeError(f"wheel {wheel_path} contains no .pyd extension")
        for member in pyds:
            data = zf.read(member)
            if len(data) < 64 or data[:2] != b"MZ":
                raise RuntimeError(f"invalid PE header in {wheel_path}:{member}")
            pe_off = struct.unpack_from("<I", data, 60)[0]
            if len(data) < pe_off + 6 or data[pe_off:pe_off + 4] != b"PE\x00\x00":
                raise RuntimeError(f"invalid PE signature in {wheel_path}:{member}")
            machine = struct.unpack_from("<H", data, pe_off + 4)[0]
            if machine != PE_MACHINE["arm64"]:
                raise RuntimeError(f"{wheel_path}:{member} is PE 0x{machine:04X}, expected ARM64 (0xAA64)")


def ensure_win_arm64_qmk_via_api_wheel(wheel_dir: Path | None = None) -> Path:
    """Locate or cross-compile `qmk_via_api-*-win_arm64.whl` (missing from PyPI)."""
    with _cache_lock("qmk-via-api-arm64"):
        return _ensure_win_arm64_qmk_via_api_wheel_unlocked(wheel_dir)


def _ensure_win_arm64_qmk_via_api_wheel_unlocked(wheel_dir: Path | None = None) -> Path:
    search_dirs = [d for d in (wheel_dir, CACHE / "wheels") if d is not None]
    for directory in search_dirs:
        if directory.is_dir():
            for cand in sorted(directory.glob("qmk_via_api-*-win_arm64.whl"), reverse=True):
                _verify_win_arm64_wheel(cand)
                print(f"   using cached wheel: {cand}", flush=True)
                return cand

    step(f"Cross-compiling qmk-via-api {QMK_VIA_API_VERSION} for Windows arm64")
    uv = shutil.which("uv")
    cargo = shutil.which("cargo")
    rustup = shutil.which("rustup")
    if not (uv and cargo and rustup):
        sys.exit(
            "building Windows arm64 requires `qmk_via_api-*-win_arm64.whl` (not published on PyPI). "
            "Install uv + Rust (rustup/cargo) + LLVM (clang-cl/lld-link), or pass --wheel-dir DIR."
        )
    clang_cl = shutil.which("clang-cl")
    lld_link = shutil.which("lld-link")
    if not (clang_cl and lld_link):
        sys.exit(
            "building qmk-via-api for Windows arm64 requires LLVM (`clang-cl` and `lld-link`, e.g. `scoop install llvm`), "
            "or pass a prebuilt wheel via --wheel-dir DIR."
        )

    sdist = CACHE / "sdist" / QMK_VIA_API_SDIST_NAME
    _download_verified(QMK_VIA_API_SDIST_URL, sdist, QMK_VIA_API_SDIST_SHA256)

    cargo_xwin_exe = shutil.which("cargo-xwin")
    xwin_bin_dir: Path | None = None
    if not cargo_xwin_exe:
        xwin_zip = CACHE / CARGO_XWIN_WIN_NAME
        _download_verified(CARGO_XWIN_WIN_URL, xwin_zip, CARGO_XWIN_WIN_SHA256)
        xwin_bin_dir = CACHE / "cargo-xwin"
        xwin_bin_dir.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(xwin_zip) as zf:
            zf.extractall(xwin_bin_dir)
        found = list(xwin_bin_dir.rglob("cargo-xwin.exe"))
        if not found:
            sys.exit(f"cargo-xwin.exe not found inside {xwin_zip}")
        cargo_xwin_exe = str(found[0])
        xwin_bin_dir = found[0].parent

    run([rustup, "target", "add", "aarch64-pc-windows-msvc"])
    out_dir = CACHE / "wheels"
    out_dir.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    if xwin_bin_dir is not None:
        env["PATH"] = f"{xwin_bin_dir}{os.pathsep}{env.get('PATH', '')}"
    env.setdefault("XWIN_CACHE_DIR", str(CACHE / "xwin"))
    jobs = str(_cpu_jobs())
    env.setdefault("CARGO_BUILD_JOBS", jobs)
    env.setdefault("NUM_JOBS", jobs)

    xwin_env_out = subprocess.check_output(
        [cargo_xwin_exe, "env", "--target", "aarch64-pc-windows-msvc", "--xwin-arch", "aarch64"],
        env=env,
        text=True,
        encoding="utf-8",
    )
    for raw_line in xwin_env_out.splitlines():
        line = raw_line.strip().rstrip(";")
        if line.startswith("unset "):
            env.pop(line[6:].strip(), None)
        elif line.startswith("export ") and "=" in line:
            key, rhs = line[7:].split("=", 1)
            key = key.strip()
            if key == "CARGO_TARGET_AARCH64_PC_WINDOWS_MSVC_RUNNER":
                continue
            tokens = shlex.split(rhs.strip())
            env[key] = tokens[0] if tokens else ""

    with tempfile.TemporaryDirectory(prefix="neos75_qmk_arm64_") as tmp:
        tmp_path = Path(tmp)
        with tarfile.open(sdist, "r:gz") as tf:
            tf.extractall(tmp_path, filter="data")
        src_dir = next(tmp_path.glob("qmk_via_api-*"))
        run(
            [uv, "tool", "run", "--from", "maturin>=1.7,<2.0", "maturin", "build",
             "--release", "--target", "aarch64-pc-windows-msvc", "--out", out_dir],
            cwd=src_dir,
            env=env,
        )

    built = sorted(out_dir.glob("qmk_via_api-*-win_arm64.whl"), reverse=True)
    if not built:
        sys.exit(f"maturin did not produce qmk_via_api-*-win_arm64.whl in {out_dir}")
    _verify_win_arm64_wheel(built[0])
    print(f"   ok: built & verified {built[0].name}", flush=True)
    return built[0]


def _bundle_win_arm64_libusb(res_dir: Path | None = None) -> Path:
    base = res_dir or RES
    whl = CACHE / LIBUSB_WHEEL_NAME
    with _cache_lock(LIBUSB_WHEEL_NAME):
        _download_verified(LIBUSB_WHEEL_URL, whl, LIBUSB_WHEEL_SHA256)
    dest = base / "flasher" / "libusb" / "libusb-1.0.dll"
    dest.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(whl) as zf:
        data = zf.read("libusb/_platform/windows/arm64/libusb-1.0.dll")
    dest.write_bytes(data)
    machine = _pe_machine(dest)
    if machine != PE_MACHINE["arm64"]:
        raise RuntimeError(f"bundled {dest} has PE machine 0x{machine or 0:04X}, expected ARM64 (0xAA64)")
    return dest


def site_packages(
    py_version: str | None = None,
    arch: str = "x64",
    res_dir: Path | None = None,
    *,
    wheel_dir: Path | None = None,
    sdk_wheel: Path | None = None,
) -> None:
    norm = normalize_arch(arch)
    base = res_dir or RES
    step(f"SDK, widget, and built-in flasher dependencies (Windows {norm})")
    target = base / "python" / "Lib" / "site-packages"
    uv = shutil.which("uv")
    sdk_target = str(sdk_wheel) if sdk_wheel is not None else str(ROOT / "sdk")
    if norm == host_arch():
        if uv:
            ver = py_version or venv_version()
            py_mm = ".".join(ver.split(".")[:2])
            platform_tag = "aarch64-pc-windows-msvc" if norm == "arm64" else "x86_64-pc-windows-msvc"
            deps = _sdk_widget_requirements()
            run([uv, "pip", "install", "--python-platform", platform_tag, "--python-version", py_mm,
                 "--only-binary", ":all:", "--target", target, *deps, *FLASHER_PACKAGES])
            run([uv, "pip", "install", "--no-deps", "--python-platform", platform_tag, "--python-version", py_mm,
                 "--target", target, sdk_target])
        else:
            run([VENV_PY, "-m", "pip", "install", "--disable-pip-version-check", "--no-warn-script-location", "-q",
                 "--target", target, f"{ROOT / 'sdk'}[widgets]", *FLASHER_PACKAGES])
    else:
        if not uv:
            sys.exit(f"uv is required to cross-install Windows {norm} packages")
        ver = py_version or venv_version()
        py_mm = ".".join(ver.split(".")[:2])
        qmk_whl = ensure_win_arm64_qmk_via_api_wheel(wheel_dir)
        third_party = [r for r in _sdk_widget_requirements() if _req_name(r) != "qmk-via-api"]
        flasher = [r for r in FLASHER_PACKAGES if _req_name(r) != "libusb-package"]
        platform_tag = "aarch64-pc-windows-msvc" if norm == "arm64" else "x86_64-pc-windows-msvc"
        run([uv, "pip", "install", "--python-platform", platform_tag, "--python-version", py_mm,
             "--only-binary", ":all:", "--target", target, *third_party, *flasher, str(qmk_whl)])
        run([uv, "pip", "install", "--no-deps", "--python-platform", platform_tag, "--python-version", py_mm,
             "--target", target, sdk_target])
    shutil.rmtree(target / "bin", ignore_errors=True)
    _prune_site_packages(target)
    if sdk_wheel is None:
        # setuptools leaves these in the source tree when it builds the wheel directly from sdk/
        shutil.rmtree(ROOT / "sdk" / "build", ignore_errors=True)
        for egg in (ROOT / "sdk" / "src").glob("*.egg-info"):
            shutil.rmtree(egg, ignore_errors=True)


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest().lower()


def _download_verified(url: str, dest: Path, expected_sha256: str) -> None:
    if dest.is_file():
        if _file_sha256(dest) == expected_sha256:
            return
        dest.unlink(missing_ok=True)
    dest.parent.mkdir(parents=True, exist_ok=True)
    print("   download", url, flush=True)
    req = urllib.request.Request(url, headers={"User-Agent": "Neos75Screen-Builder"})
    tmp_path: Path | None = None
    try:
        h = hashlib.sha256()
        with (urllib.request.urlopen(req, timeout=60) as resp,
              tempfile.NamedTemporaryFile(dir=dest.parent, prefix=f"{dest.stem}_", suffix=".part", delete=False) as out_f):
            tmp_path = Path(out_f.name)
            while chunk := resp.read(256 * 1024):
                out_f.write(chunk)
                h.update(chunk)
        actual = h.hexdigest().lower()
        if actual != expected_sha256:
            raise ValueError(f"SHA-256 mismatch for {dest.name}: {actual} != {expected_sha256}")
        tmp_path.replace(dest)
    except BaseException:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise


def load_prebuilt_bundle(directory: Path) -> dict:
    bundle = {}
    for version in make_patch.RELEASE_VERSIONS:
        for target in make_patch.release_targets(version):
            name = (make_patch.prebuilt_subdir(version) / target.name).as_posix()
            loaded = make_patch.load_prebuilt(target, directory, version=version)
            if loaded is None:
                raise ValueError(f"预编译补丁缺少 {name}/manifest.json：{directory}")
            code, _, manifest = loaded
            bundle[name] = (code, manifest)
    return bundle


def flasher_bundle(prebuilt=None, *, stage_only=False, arch: str = "x64", res_dir: Path | None = None) -> None:
    base = res_dir or RES
    step(f"Built-in screen firmware flasher ({arch})")
    for rel_src, rel_dst in FLASHER_FILES:
        src = ROOT / rel_src
        if not src.is_file():
            sys.exit(f"missing flasher source file: {src}")
        dst = base / rel_dst
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

    dest = base / "flasher" / "prebuilt"
    if prebuilt is not None:
        for name, (code, manifest) in prebuilt.items():
            directory = dest / name
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "rt_release_code.bin").write_bytes(code)
            (directory / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    else:
        try:
            make_patch.compiler()
        except ValueError as exc:
            hint = f"{exc}。请传入 --prebuilt-dir DIR，或安装 Arm GNU 14.3.Rel1。"
            if MAC and stage_only:
                step(f"开发暂存跳过预编译补丁。{hint}")
                return
            sys.exit(hint)
        make_patch.build_all_releases(dest)
    if MAC:
        return

    if normalize_arch(arch) == "arm64":
        dll = _bundle_win_arm64_libusb(base)
        print(f"   ok: bundled official ARM64 libusb ({dll.name})", flush=True)

    zadig_cache = CACHE / ZADIG_FILENAME
    with _cache_lock(ZADIG_FILENAME):
        _download_verified(ZADIG_URL, zadig_cache, ZADIG_SHA256)
    tools_dst = base / "flasher" / "tools"
    tools_dst.mkdir(parents=True, exist_ok=True)
    shutil.copy2(zadig_cache, tools_dst / ZADIG_FILENAME)
    (tools_dst / "zadig.ini").write_text(ZADIG_INI, encoding="utf-8", newline="\r\n")


def design(res_dir: Path | None = None, *, sync_fonts: bool = True) -> None:
    base = res_dir or RES
    step("Pages and artwork")
    if sync_fonts:
        run([sys.executable, ROOT / "tools/sync_fonts.py"])
    for sub, ignore in DESIGN:
        src = ROOT / "design" / sub
        if not src.is_dir():
            if sub.startswith("official"):
                sys.exit("design/official/jpg is missing: run setup.ps1 (or tools/ui_pack.py) first")
            if sub.startswith("vendor"):
                sys.exit("design/vendor/misans is missing: run setup.ps1 first")
            continue
        shutil.copytree(src, base / "design" / sub,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", *ignore), dirs_exist_ok=True)
    from neos75screen.live import distribution
    distribution.build(ROOT, base)
    shutil.copy2(ROOT / "design" / "SOURCES.md", base / "design" / "SOURCES.md")
    definition = ROOT / "design" / "official" / "AULA-Neos75_via_v3.json"   # keyboard layout (from Aula Hub)
    if definition.is_file():
        shutil.copy2(definition, base / "design" / "official" / definition.name)
    else:
        print("   (no design/official/AULA-Neos75_via_v3.json: the keyboard page shows the key matrix instead)")
    fake = base / "sdk" / "tests"
    fake.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "sdk" / "tests" / "fake_device.py", fake / "fake_device.py")
    copy_skill(base / "skill")
    for manifest in (ROOT / "examples").glob("*/plugin.json"):
        shutil.copytree(manifest.parent, base / "examples" / manifest.parent.name, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".*"))


def copy_skill(target: Path) -> None:
    """Keep relative references usable when an agent reads the installed SKILL.md directly."""
    shutil.copytree(ROOT / ".claude" / "skills" / "neos75-screen", target, dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    api = "sdk/src/neos75screen/service/API.md"
    guide = "docs/PAGE_PLUGINS.md"
    shutil.copy2(ROOT / guide, target / "PAGE_PLUGINS.md")
    api_doc = (ROOT / api).read_text(encoding="utf-8").replace(f"](../../../../{guide})", "](PAGE_PLUGINS.md)")
    (target / "API.md").write_text(api_doc, encoding="utf-8", newline="\n")
    entry = target / "SKILL.md"
    text = entry.read_text(encoding="utf-8").replace(f"](../../../{api})", "](API.md)")
    text = text.replace(f"](../../../{guide})", "](PAGE_PLUGINS.md)")
    entry.write_text(text, encoding="utf-8", newline="\n")


def build_info(version: str, arch: str | None = None, res_dir: Path | None = None) -> None:
    base = res_dir or RES
    pre_name = prerelease_channel_name(version)
    info = {
        "version": version,
        "arch": normalize_arch(arch) if arch else host_arch(),
        "channel": "beta" if pre_name is not None else "stable",
        "prerelease": pre_name is not None,
        "repo": None,
        "built": dt.datetime.now().isoformat(timespec="seconds"),
    }
    if MAC:
        # Ignore Mach-O UUID and ad-hoc signature churn between otherwise identical helper builds.
        native = ROOT / "native/macos"
        sources = [ROOT / "tools/build_mac_helper.py", native / "AudioRing.h", native / "AudioRing.c",
                   *sorted(native.glob("*.swift"))]
        info["helperSource"] = hashlib.sha256("".join(_file_sha256(f) for f in sources).encode()).hexdigest()
    (base / "build-info.json").write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")


def icon() -> None:
    step("Icon")
    from PIL import Image
    official = ROOT / "design" / "official" / "jpg" / "sg25.jpg"
    if official.is_file():   # the chrome ring of the official artwork, as the window and tray use
        img = Image.open(official).convert("RGBA").crop((53, 3, 53 + 134, 3 + 134))
    else:
        img = Image.open(APP / "assets" / "ring.png").convert("RGBA")
    if MAC:
        img.resize((1024, 1024), Image.LANCZOS).save(BUILD / "icon.icns")
        return
    img = img.resize((256, 256), Image.LANCZOS)
    img.save(BUILD / "icon.ico", sizes=[(s, s) for s in (16, 24, 32, 48, 64, 128, 256)])


def _clean_smoke_env(resources: Path, sandbox: Path) -> dict[str, str]:
    """Build an isolated, clean-machine environment (empty home/appdata/backup, no toolchain, blocked external proxy)."""
    drop = {
        "PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV",
        "NEOS75_CUSTOM", "NEOS75_HOME", "NEOS75_BACKUP",
        "NEOS75_TOOLCHAIN", "NEOS75_PREBUILT", "NEOS75_ZADIG", "NEOS75_WORK_TMP",
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
        "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    }
    env = {k: v for k, v in os.environ.items() if k not in drop}
    home = sandbox / "home"
    appdata = sandbox / "appdata"
    local_appdata = sandbox / "localappdata"
    backup = sandbox / "backup"
    for d in (home, appdata, local_appdata, backup):
        d.mkdir(parents=True, exist_ok=True)
    env["HOME"] = env["USERPROFILE"] = str(home)
    env["NEOS75_ROOT"] = str(resources)
    env["NEOS75_HOME"] = str(home)
    env["NEOS75_BACKUP"] = str(backup)
    env["NEOS75_TOOLCHAIN"] = str(sandbox / "no_toolchain")
    env["APPDATA"] = str(appdata)
    env["LOCALAPPDATA"] = str(local_appdata)
    env["HTTP_PROXY"] = "http://127.0.0.1:1"
    env["HTTPS_PROXY"] = "http://127.0.0.1:1"
    env["NO_PROXY"] = "127.0.0.1,localhost"
    return env


def _smoke_service_clean_env(exe: Path, env: dict[str, str], sandbox: Path) -> None:
    """Start the bundled neos75d in --fake mode against an empty NEOS75_HOME, verify HTTP API, and shut down cleanly."""
    svc_json = Path(env["NEOS75_HOME"]) / "service.json"
    cmd = [str(exe), *(["-I"] if MAC else []), "-B", "-m", "neos75screen.service",
           "--port", "0", "--fake", "--no-run", "--no-preview"]
    proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 15.0
        info = None
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                out, err = proc.communicate(timeout=5)
                raise RuntimeError(f"bundled neos75d exited early ({proc.returncode}):\n{out}\n{err}")
            if svc_json.is_file():
                try:
                    info = json.loads(svc_json.read_text(encoding="utf-8"))
                    if info.get("port") and info.get("token"):
                        break
                except (OSError, ValueError):
                    pass
            time.sleep(0.15)
        if not info:
            raise RuntimeError(f"bundled neos75d did not publish {svc_json} within 15 s")
        base = f"http://127.0.0.1:{info['port']}"
        headers = {"X-Neos75-Token": info["token"]}
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(urllib.request.Request(f"{base}/api/health"), timeout=5) as r:
            health = json.loads(r.read().decode("utf-8"))
            assert health.get("ok") is True and health.get("fake") is True, health
        with opener.open(urllib.request.Request(f"{base}/api/status", headers=headers), timeout=5) as r:
            status = json.loads(r.read().decode("utf-8"))
            assert status.get("service", {}).get("fake") is True, status
        with opener.open(urllib.request.Request(f"{base}/api/pages", headers=headers), timeout=5) as r:
            pages = json.loads(r.read().decode("utf-8"))
            assert isinstance(pages, list) and len(pages) >= 1 and all(p.get("known") for p in pages), pages
        with opener.open(urllib.request.Request(f"{base}/api/widgets", headers=headers), timeout=5) as r:
            widgets = json.loads(r.read().decode("utf-8"))
            assert isinstance(widgets, list) and len(widgets) >= 10, f"unexpected widgets: {widgets}"
        with opener.open(urllib.request.Request(f"{base}/api/shutdown", method="POST", headers=headers), timeout=5) as r:
            assert r.status == 200
        rc = proc.wait(timeout=10)
        assert rc == 0, f"bundled neos75d shutdown exited with {rc}"
        print(f"   ok: clean-env neos75d startup/API/shutdown ({len(widgets)} widgets, port {info['port']})", flush=True)
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


def _smoke_flasher_clean_env(exe: Path, resources: Path, env: dict[str, str], sandbox: Path) -> None:
    """Verify packaged flasher in a clean, offline environment (no toolchain, no backup, blocked network, zero USB)."""
    # Exercise the packaged probe with only enumeration stubbed out.
    tools_dir = resources / "flasher" / "tools"
    probe_code = (f"import sys; sys.path.insert(0, {str(tools_dir)!r}); import patch_screen; "
                  "patch_screen.find_dfu_device = lambda: (None, None); "
                  "patch_screen.dfu_ops.windows_dfu_problem = lambda: None; "
                  "raise SystemExit(patch_screen.main(['--probe-json']))")
    # patch_screen writes UTF-8 even on Windows hosts with a GBK console.
    out = subprocess.check_output([str(exe), "-B", "-c", probe_code], env=env, encoding="utf-8")
    info = json.loads(out.strip())
    assert info.get("supported") is True, f"flasher unsupported in bundle: {info}"
    assert info.get("supports_backup_free_restore") is True, info
    assert info.get("prebuilt_ready") is True, f"prebuilt patches not ready in bundle: {info}"
    assert info.get("latest_patch_version") == make_patch.PATCH_VERSION, info
    assert info.get("latest_flags2") == make_patch.RELEASE_FLAGS2, info
    assert info.get("patch_engine") == "prebuilt", f"unexpected patch engine: {info}"
    assert info.get("toolchain_ready") is False, f"clean env unexpectedly saw toolchain: {info}"
    assert info.get("zadig_bundled") is (not MAC), f"bundled Zadig missing in bundle: {info}"
    assert info.get("backups") == [], f"clean env unexpectedly saw backups: {info}"

    if not MAC:
        zadig_exe = resources / "flasher" / "tools" / ZADIG_FILENAME
        zadig_ini = resources / "flasher" / "tools" / "zadig.ini"
        assert zadig_ini.is_file(), f"missing {zadig_ini}"
        assert _file_sha256(zadig_exe) == ZADIG_SHA256, f"Zadig SHA-256 mismatch at {zadig_exe}"
        cfg = configparser.ConfigParser()
        cfg.read(zadig_ini, encoding="utf-8")
        assert cfg.getboolean("general", "exit_on_success") is True
        assert cfg.getboolean("device", "list_all") is True
        assert cfg.getint("driver", "default_driver") == 0
        print("   ok: clean-env probe, prebuilt manifest & offline Zadig 2.9 verified", flush=True)

    # Run real Step 1 in clean offline env (USB/HID stubbed so attached hardware is NEVER touched).
    clean_step1_code = r"""
import io, json, os, sys
from pathlib import Path

tools_dir = Path(os.environ["NEOS75_ROOT"]) / "flasher" / "tools"
sys.path.insert(0, str(tools_dir))
import patch_screen

def reject(*a, **kw):
    raise AssertionError("clean-env smoke test must never touch real USB/HID")

patch_screen.find_dfu_device = lambda: (None, None)
patch_screen.dfu_ops.windows_dfu_problem = lambda: None
patch_screen.probe_hid_screen = lambda: None
patch_screen.enter_dfu_via_hid = reject
patch_screen.open_dfu_with_driver_help = reject
patch_screen._aula_hub_running = lambda: False

# A) Normal all-in-one packaged mode: Step 1 uses prebuilt offline (no download, no .toolchain_tmp), reaches Step 2.
buf_ok = io.StringIO()
old_out, old_in = sys.stdout, sys.stdin
sys.stdout, sys.stdin = buf_ok, io.StringIO()
try:
    rc_ok = patch_screen.main(["--gui-json", "--backup", os.environ["NEOS75_BACKUP"]])
finally:
    sys.stdout, sys.stdin = old_out, old_in
evts_ok = [json.loads(ln) for ln in buf_ok.getvalue().splitlines() if ln.strip()]
steps_ok = [(e["step"], e["title"]) for e in evts_ok if e.get("type") == "step"]
assert rc_ok == 1, f"expected no-keyboard stop at step 2, got rc={rc_ok} evts={evts_ok}"
assert steps_ok[:2] == [(1, "检查桌面服务、冲突程序与内置补丁"), (2, "探测键盘屏幕状态（HID / DFU）")], steps_ok
assert evts_ok[-1]["type"] == "error" and "未检测到 Neos75 键盘屏幕" in evts_ok[-1]["message"], evts_ok[-1]
home = Path(os.environ["NEOS75_HOME"])
assert not (home / "flashing.lock").exists(), "flashing.lock leaked after exit"
assert not (Path(os.environ["NEOS75_TOOLCHAIN"]).parent / ".toolchain_tmp").exists(), "unexpected toolchain download dir"

if sys.platform != "win32":
    raise SystemExit(0)

# B) Fallback download-failure regression check (empty prebuilt + blocked proxy): never mask error with WinError 32.
empty_pre = home / "empty_prebuilt"
empty_pre.mkdir(parents=True, exist_ok=True)
os.environ["NEOS75_PREBUILT"] = str(empty_pre)
buf_fb = io.StringIO()
sys.stdout, sys.stdin = buf_fb, io.StringIO()
try:
    rc_fb = patch_screen.main(["--gui-json", "--backup", os.environ["NEOS75_BACKUP"]])
finally:
    sys.stdout, sys.stdin = old_out, old_in
evts_fb = [json.loads(ln) for ln in buf_fb.getvalue().splitlines() if ln.strip()]
assert rc_fb == 1 and evts_fb[-1]["type"] == "error", evts_fb
err_msg = evts_fb[-1]["message"]
assert "下载 Arm 编译工具链失败" in err_msg, err_msg
assert "WinError 32" not in err_msg and "另一个程序正在使用" not in err_msg, err_msg
tmp_tc = Path(os.environ["NEOS75_TOOLCHAIN"]).parent / ".toolchain_tmp"
assert not list(tmp_tc.glob("*.part")) if tmp_tc.exists() else True, f"leftover .part files in {tmp_tc}"
print("   ok: clean-env Step 1 offline prebuilt & blocked-network regression verified")
"""
    subprocess.run([str(exe), "-B", "-c", clean_step1_code], env=env, check=True)

    stock_app = (Path(os.environ["NEOS75_BACKUP"]).expanduser()
                 if os.environ.get("NEOS75_BACKUP") else Path.home() / "Tools" / "aula_neos75_backup") / "app_8000_7F000.bin"
    if stock_app.is_file():
        run([exe, "-B", "-c",
             "import sys; from pathlib import Path; "
             f"sys.path.insert(0, {str(resources / 'flasher' / 'firmware')!r}); "
             "import make_patch; "
             f"img, meta = make_patch.apply_prebuilt(Path({str(stock_app)!r}).read_bytes()); "
             "print('   ok: offline prebuilt apply ->', meta['target'], meta['sha256'][:16])"],
            env=env)


def _detect_resources_arch(resources: Path) -> str:
    bi = resources / "build-info.json"
    if bi.is_file():
        try:
            data = json.loads(bi.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("arch"):
                return normalize_arch(str(data["arch"]))
        except (OSError, ValueError):
            pass
    name = resources.parent.name.lower()
    if "arm64" in name:
        return "arm64"
    if not MAC and name == "win-unpacked":
        return "x64"
    if MAC and name == "mac":
        return "x64"
    return host_arch()


def _verify_resources_arch(resources: Path, arch: str, *, mac: bool = MAC) -> None:
    norm = normalize_arch(arch)
    if mac:
        expected = MACHO_ARCH[norm]
        helper = resources / "helpers/Neos75Helper"
        adapter = resources / "helpers/media-remote"
        for name in ("mediaremote-adapter.pl", "MediaRemoteAdapter.framework", "MediaRemoteAdapterTestClient"):
            if not (adapter / name).exists():
                raise RuntimeError(f"missing optional system media asset: {adapter / name}")
        binaries: list[Path] = [
            helper,
            adapter / "MediaRemoteAdapter.framework/Versions/A/MediaRemoteAdapter",
            adapter / "MediaRemoteAdapterTestClient",
            resources / "python/bin/python3",
        ]
        for sp_dir in (resources / "python").glob("lib/python*/site-packages"):
            binaries.extend(p for p in sp_dir.rglob("*") if p.is_file() and p.suffix in (".so", ".dylib"))
        for lib in (resources / "python/lib").glob("libpython*.dylib"):
            if lib.is_file() and not lib.is_symlink():
                binaries.append(lib)
        def _check_macho(binary: Path) -> None:
            if not binary.exists():
                raise RuntimeError(f"missing macOS {norm} binary: {binary}")
            archs = subprocess.check_output(["lipo", "-archs", str(binary)], text=True).split()
            if expected not in archs:
                raise RuntimeError(f"{binary} has Mach-O archs {archs}, expected {expected}")

        with ThreadPoolExecutor(max_workers=min(_cpu_jobs(), max(1, len(binaries)))) as pool:
            list(pool.map(_check_macho, binaries))
        print(f"   ok: verified {len(binaries)} Mach-O binaries contain {expected}", flush=True)
        return

    expected_pe = PE_MACHINE[norm]
    py_dir = resources / "python"
    binaries = [py_dir / "python.exe", *py_dir.glob("python3*.dll")]
    sp_dir = py_dir / "Lib/site-packages"
    if sp_dir.is_dir():
        binaries.extend(p for p in sp_dir.rglob("*") if p.is_file() and p.suffix.lower() in (".pyd", ".dll"))
    if norm == "arm64":
        binaries.append(resources / "flasher/libusb/libusb-1.0.dll")

    def _check_pe(binary: Path) -> None:
        if not binary.is_file():
            raise RuntimeError(f"missing Windows {norm} binary: {binary}")
        got = _pe_machine(binary)
        if got != expected_pe:
            raise RuntimeError(f"{binary} has PE machine 0x{got or 0:04X}, expected {norm} (0x{expected_pe:04X})")

    with ThreadPoolExecutor(max_workers=min(_cpu_jobs(), max(1, len(binaries)))) as pool:
        list(pool.map(_check_pe, binaries))
    required_pkgs = ("neos75screen", "hid", "PIL", "psutil", "qmk_via_api", "usb")
    for pkg in required_pkgs:
        has_pkg = (sp_dir / pkg).is_dir() or any(sp_dir.glob(f"{pkg}.*"))
        if not has_pkg:
            raise RuntimeError(f"missing required package {pkg!r} in {sp_dir}")
    print(f"   ok: verified {len(binaries)} PE binaries match Windows {norm} (0x{expected_pe:04X})", flush=True)


def verify_bundle_arch(unpacked_dir: Path, arch: str) -> None:
    """Verify the top-level Electron binary and all bundled native libraries match `arch`."""
    norm = normalize_arch(arch)
    mac = unpacked_dir.suffix == ".app"
    resources = unpacked_dir / ("Contents/Resources" if mac else "resources")
    if mac:
        expected = MACHO_ARCH[norm]
        app_bin = unpacked_dir / "Contents/MacOS/Neos75Screen"
        archs = subprocess.check_output(["lipo", "-archs", str(app_bin)], text=True).split()
        if expected not in archs:
            raise RuntimeError(f"{app_bin} has Mach-O archs {archs}, expected {expected}")
    else:
        app_bin = unpacked_dir / "Neos75Screen.exe"
        got = _pe_machine(app_bin)
        if got != PE_MACHINE[norm]:
            raise RuntimeError(f"{app_bin} has PE machine 0x{got or 0:04X}, expected {norm} (0x{PE_MACHINE[norm]:04X})")
    _verify_resources_arch(resources, norm, mac=mac)


def smoke(resources: Path = RES, arch: str | None = None, *, verify_arch: bool = True) -> None:
    target_arch = normalize_arch(arch) if arch else _detect_resources_arch(resources)
    step(f"Clean-environment smoke check ({resources}, {target_arch})")
    has_flasher = not MAC or (resources / "flasher/prebuilt").is_dir()
    static_checks = [lambda: run([sys.executable, ROOT / "tools/sync_fonts.py", "--verify", resources / "design/vendor"])]
    if has_flasher:
        static_checks.append(lambda: load_prebuilt_bundle(resources / "flasher/prebuilt"))
    if verify_arch:
        static_checks.append(lambda: _verify_resources_arch(resources, target_arch, mac=MAC))
    with ThreadPoolExecutor(max_workers=len(static_checks)) as pool:
        for fut in [pool.submit(fn) for fn in static_checks]:
            fut.result()
    if not can_execute_target_arch(target_arch):
        if not MAC and has_flasher:
            zadig_exe = resources / "flasher" / "tools" / ZADIG_FILENAME
            zadig_ini = resources / "flasher" / "tools" / "zadig.ini"
            if not zadig_ini.is_file() or _file_sha256(zadig_exe) != ZADIG_SHA256:
                raise RuntimeError(f"bundled Zadig verification failed in {resources}")
        pages = list((resources / "bundled-plugins").glob("*/*.html"))
        if len(pages) < 10:
            raise RuntimeError(f"expected >= 10 pages in {resources / 'bundled-plugins'}, found {len(pages)}")
        print(f"   ok: cross-arch static smoke verified ({target_arch} on {host_arch()} host; {len(pages)} pages)", flush=True)
        return
    if MAC:
        imports = ("neos75screen.service.server, neos75screen.live.runner, neos75screen.live._spectrum, "
                   "neos75screen.live._artwork, hid, qmk_via_api, PIL.Image, psutil, usb, libusb_package")
        exe = resources / "python/bin/python3"
    else:
        imports = IMPORTS
        exe = resources / "python/python.exe"
    with tempfile.TemporaryDirectory(prefix="neos75_clean_smoke_") as tmp_dir:
        root_sandbox = Path(tmp_dir)

        def _check_imports() -> None:
            sb = root_sandbox / "imports"
            env = _clean_smoke_env(resources, sb)
            run([exe, *(["-I"] if MAC else []), "-B", "-c",
                 f"import math, sys, {imports}; from neos75screen.live import library; "
                 "from neos75screen.live._spectrum import SpectrumAnalyzer; "
                 "assert 'numpy' not in sys.modules and 'soundcard' not in sys.modules; "
                 "n = len(library.widgets()); assert n >= 10, n; "
                 "a = SpectrumAnalyzer(48000); "
                 "tone = [0.5 * math.sin(2.0 * math.pi * 1000.0 * i / 48000.0) for i in range(2048)]; "
                 "lvl = a.push_mono(tone); assert lvl is not None and len(lvl) == 24 and max(lvl) > 0.7, lvl; "
                 "print('   ok:', n, 'pages + pure-Python FFT spectrum')"], env=env)

        def _check_service() -> None:
            sb = root_sandbox / "service"
            env = _clean_smoke_env(resources, sb)
            _smoke_service_clean_env(exe, env, sb)

        def _check_mac_helpers() -> None:
            sb = root_sandbox / "helper"
            env = _clean_smoke_env(resources, sb)
            helper = resources / "helpers/Neos75Helper"
            for command, key in (("capabilities", "permissions"), ("sensors", "thermal_state")):
                payload = json.loads(subprocess.check_output([helper, command], env=env, timeout=10))
                if not isinstance(payload, dict) or key not in payload:
                    raise RuntimeError(f"invalid helper {command} response: {payload!r}")
            run([exe, "-I", "-B", "-c",
                 "import libusb_package; from pathlib import Path; "
                 "p = Path(libusb_package.find_library('libusb-1.0')).resolve(strict=True); "
                 f"assert p.is_relative_to(Path({str(resources / 'python')!r}).resolve()), p"], env=env)

        def _check_flasher() -> None:
            sb = root_sandbox / "flasher"
            env = _clean_smoke_env(resources, sb)
            _smoke_flasher_clean_env(exe, resources, env, sb)

        live_tasks = [_check_imports, _check_service]
        if MAC:
            live_tasks.append(_check_mac_helpers)
        if has_flasher:
            live_tasks.append(_check_flasher)
        with ThreadPoolExecutor(max_workers=len(live_tasks)) as pool:
            for fut in [pool.submit(fn) for fn in live_tasks]:
                fut.result()


def _yaml_scalar(text: str, key: str) -> str | None:
    m = re.search(rf"(?m)^{re.escape(key)}:\s*(.+?)\s*$", text)
    if not m:
        return None
    val = m.group(1).strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        return val[1:-1]
    return val


def _parse_manifest_files(text: str) -> list[dict[str, str | int]]:
    entries: list[dict[str, str | int]] = []
    in_files = False
    cur: dict[str, str | int] | None = None
    for raw in text.splitlines():
        if re.match(r"^files:\s*$", raw):
            in_files = True
            continue
        if in_files and raw and not raw[0].isspace():
            in_files = False
            cur = None
            continue
        if not in_files or not raw.strip():
            continue
        m_item = re.match(r"^\s+-\s+([A-Za-z0-9_]+):\s*(.+?)\s*$", raw)
        if m_item:
            cur = {}
            entries.append(cur)
            k, v = m_item.group(1), m_item.group(2).strip().strip("'\"")
            cur[k] = int(v) if k == "size" and v.isdigit() else v
            continue
        m_field = re.match(r"^\s+([A-Za-z0-9_]+):\s*(.+?)\s*$", raw)
        if m_field and cur is not None:
            k, v = m_field.group(1), m_field.group(2).strip().strip("'\"")
            cur[k] = int(v) if k == "size" and v.isdigit() else v
    return entries


def _file_sha512_b64(path: Path) -> str:
    digest = hashlib.sha512()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return base64.b64encode(digest.digest()).decode("ascii")


def write_windows_update_manifests(dist_dir: Path, version: str, arches: tuple[str, ...] | list[str]) -> Path:
    """Emit unified multi-arch `latest.yml` (and `<pre>.yml` for prereleases) with x64 ordered first."""
    ordered = sorted(
        dict.fromkeys(normalize_arch(a) for a in arches),
        key=lambda a: (0 if a == "x64" else 1, a),
    )
    if not ordered:
        raise RuntimeError("no Windows architectures specified for manifest generation")

    def _hash_one(arch: str) -> tuple[str, str, int]:
        exe_name = windows_installer_name(version, arch)
        exe = dist_dir / exe_name
        if not exe.is_file():
            raise RuntimeError(f"missing installer for manifest generation: {exe}")
        return exe_name, _file_sha512_b64(exe), exe.stat().st_size

    with ThreadPoolExecutor(max_workers=len(ordered)) as pool:
        entries = list(pool.map(_hash_one, ordered))
    release_date = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    lines = [f"version: {version}", "files:"]
    for exe_name, sha512, size in entries:
        lines.extend([
            f"  - url: {exe_name}",
            f"    sha512: {sha512}",
            f"    size: {size}",
        ])
    primary_name, primary_sha512, _ = entries[0]
    lines.extend([
        f"path: {primary_name}",
        f"sha512: {primary_sha512}",
        f"releaseDate: '{release_date}'",
        "",
    ])
    manifest = "\n".join(lines)
    latest_yml = dist_dir / "latest.yml"
    latest_yml.write_text(manifest, encoding="utf-8")
    pre_name = prerelease_channel_name(version)
    if pre_name is not None:
        (dist_dir / f"{pre_name}.yml").write_text(manifest, encoding="utf-8")
    return latest_yml


def verify_updater_artifacts(
    dist_dir: Path,
    unpacked_resources: Path,
    version: str,
    arches: tuple[str, ...] | list[str] | None = None,
) -> None:
    """Validate app-update.yml, latest.yml (and <channel>.yml for prereleases), and .blockmap gzip JSON."""
    pre_name = prerelease_channel_name(version)
    if pre_name is not None and pre_name not in SUPPORTED_PRERELEASE_CHANNELS:
        raise RuntimeError(
            f"unsupported prerelease channel {pre_name!r} in version {version!r}: "
            f"use one of {SUPPORTED_PRERELEASE_CHANNELS} (e.g. 1.8.0-beta.1) so electron-updater can upgrade to stable"
        )

    app_update_yml = unpacked_resources / "app-update.yml"
    if not app_update_yml.is_file():
        raise RuntimeError(f"missing electron-updater config in bundle: {app_update_yml}")
    cfg = app_update_yml.read_text(encoding="utf-8")
    for key, expected in (("provider", "github"), ("owner", "Tsukumi233"), ("repo", "aula-neos75-screen")):
        got = _yaml_scalar(cfg, key)
        if got != expected:
            raise RuntimeError(f"{app_update_yml} has {key}={got!r}, expected {expected!r}")
    if not _yaml_scalar(cfg, "updaterCacheDirName"):
        raise RuntimeError(f"{app_update_yml} missing updaterCacheDirName")
    if re.search(r"(?m)^publisherName\s*:", cfg):
        raise RuntimeError(f"{app_update_yml} must not declare publisherName for unsigned Windows builds")
    if re.search(r"(?m)^channel\s*:", cfg):
        raise RuntimeError(f"{app_update_yml} must not hardcode channel (breaks runtime stable/beta channel switching)")

    if arches is not None:
        ordered_arches = sorted(
            dict.fromkeys(normalize_arch(a) for a in arches),
            key=lambda a: (0 if a == "x64" else 1, a),
        )
        exe_names = [windows_installer_name(version, a) for a in ordered_arches]
    else:
        found_tagged = [windows_installer_name(version, a) for a in WIN_ARCHES if (dist_dir / windows_installer_name(version, a)).is_file()]
        exe_names = found_tagged if found_tagged else [windows_installer_name(version, None)]

    latest_yml = dist_dir / "latest.yml"
    if not latest_yml.is_file():
        raise RuntimeError(f"missing electron-updater release artifact: {latest_yml}")
    manifest = latest_yml.read_text(encoding="utf-8")
    if _yaml_scalar(manifest, "version") != version:
        raise RuntimeError(f"{latest_yml} version={_yaml_scalar(manifest, 'version')!r}, expected {version!r}")

    parsed_files = {str(item.get("url")): item for item in _parse_manifest_files(manifest) if item.get("url")}
    primary_exe_name = exe_names[0]
    if _yaml_scalar(manifest, "path") != primary_exe_name:
        raise RuntimeError(f"{latest_yml} path={_yaml_scalar(manifest, 'path')!r}, expected {primary_exe_name!r}")

    def _verify_one(item: tuple[int, str]) -> None:
        idx, exe_name = item
        exe = dist_dir / exe_name
        if not exe.is_file():
            raise RuntimeError(f"no installer at {exe}")
        actual_sha512 = _file_sha512_b64(exe)
        actual_size = exe.stat().st_size
        entry = parsed_files.get(exe_name)
        if not entry:
            raise RuntimeError(f"{latest_yml} missing files[] entry for {exe_name}")
        if entry.get("sha512") != actual_sha512:
            raise RuntimeError(f"{latest_yml} sha512 mismatch for {exe_name}")
        if entry.get("size") != actual_size:
            raise RuntimeError(f"{latest_yml} size mismatch for {exe_name} (actual {actual_size})")
        if idx == 0 and _yaml_scalar(manifest, "sha512") != actual_sha512:
            raise RuntimeError(f"{latest_yml} sha512 mismatch for {exe_name}")

        blockmap = dist_dir / f"{exe_name}.blockmap"
        if not blockmap.is_file():
            raise RuntimeError(f"missing electron-updater release artifact: {blockmap}")
        try:
            bm_data = json.loads(gzip.decompress(blockmap.read_bytes()).decode("utf-8"))
        except Exception as exc:
            raise RuntimeError(f"invalid gzip/JSON blockmap {blockmap}: {exc}") from exc
        if not isinstance(bm_data, dict) or not bm_data.get("files"):
            raise RuntimeError(f"blockmap {blockmap} missing files table")

    with ThreadPoolExecutor(max_workers=max(1, len(exe_names))) as pool:
        list(pool.map(_verify_one, enumerate(exe_names)))

    if pre_name is not None:
        channel_yml = dist_dir / f"{pre_name}.yml"
        if not channel_yml.is_file():
            raise RuntimeError(f"missing prerelease channel manifest: {channel_yml}")
        if channel_yml.read_text(encoding="utf-8") != manifest:
            raise RuntimeError(f"{channel_yml} differs from {latest_yml}")


def verify_slim_bundle(unpacked_dir: Path) -> None:
    """Ensure size-optimization invariants hold in the packaged output (locales, MiSansVF, no heavy deps)."""
    mac = unpacked_dir.suffix == ".app"
    resources = unpacked_dir / ("Contents/Resources" if mac else "resources")
    if mac:
        helper = resources / "helpers/Neos75Helper"
        if not helper.is_file() or not os.access(helper, os.X_OK):
            raise RuntimeError(f"missing executable: {helper}")
        if not (APP / "mac-entitlements.plist").is_file():
            raise RuntimeError("missing app/mac-entitlements.plist")
    locales_dir = unpacked_dir / "locales"
    if locales_dir.is_dir():
        paks = sorted(p.name for p in locales_dir.glob("*.pak"))
        if len(paks) > 4:
            raise RuntimeError(f"electronLanguages trim did not take effect: {len(paks)} locale .pak files in {locales_dir}")
        for required in ("zh-CN.pak", "en-US.pak"):
            if required not in paks:
                raise RuntimeError(f"missing required Electron locale {required} in {locales_dir}: {paks}")
    asar = resources / "app.asar"
    if asar.is_file():
        with asar.open("rb") as fh:
            fh.seek(12)
            header_len = struct.unpack("<I", fh.read(4))[0]
            header = fh.read(header_len).decode("utf-8", errors="ignore")
        if '"misans"' in header:
            raise RuntimeError(f"duplicate node_modules/misans leaked into {asar}")
        if '"cn-fontsource-' in header:
            raise RuntimeError(f"duplicate node_modules/cn-fontsource-* leaked into {asar}")
    misans_dir = resources / "design" / "vendor" / "misans"
    misans_mb = sum(f.stat().st_size for f in misans_dir.rglob("*") if f.is_file()) / 1024 / 1024
    if misans_mb > 6.0:
        raise RuntimeError(f"expected single MiSansVF (~4.5 MiB), got {misans_mb:.2f} MiB in {misans_dir}")
    python = resources / "python"
    sp_dirs = python.glob("lib/python*/site-packages") if mac else [python / "Lib/site-packages"]
    for sp_dir in sp_dirs:
        forbidden = ("numpy", "numpy.libs", "soundcard", "cffi", "pycparser", "keystone")
        leaked = [name for name in forbidden if (sp_dir / name).exists()]
        if leaked:
            raise RuntimeError(f"heavy/removed packages leaked into {sp_dir}: {leaked}")
    py_mb = sum(f.stat().st_size for f in python.rglob("*") if f.is_file()) / 1024 / 1024
    print(f"   ok: slim bundle verified (locales={paks if locales_dir.is_dir() else 'mac'}, "
          f"MiSansVF={misans_mb:.2f} MiB, python={py_mb:.1f} MiB)", flush=True)


def _electron_builder_bin() -> Path:
    name = "electron-builder.cmd" if sys.platform == "win32" else "electron-builder"
    candidate = APP / "node_modules" / ".bin" / name
    if candidate.is_file():
        return candidate
    found = shutil.which("electron-builder.cmd") or shutil.which("electron-builder")
    if found:
        return Path(found)
    sys.exit(f"electron-builder not found at {candidate}; run `npm --prefix app install`")


def _electron_builder_cmd() -> list[str | Path]:
    """Command prefix for electron-builder; on Windows, preload tools/win_fs_retry.cjs to survive AV EBUSY locks."""
    if not MAC and sys.platform == "win32":
        node = shutil.which("node")
        cli_js = APP / "node_modules" / "electron-builder" / "cli.js"
        preload = ROOT / "tools" / "win_fs_retry.cjs"
        if node and cli_js.is_file() and preload.is_file():
            return [node, "-r", preload, cli_js]
    return [_electron_builder_bin()]


def _is_win_transient_lock(exc: OSError) -> bool:
    if isinstance(exc, PermissionError):
        return True
    return getattr(exc, "winerror", None) in (5, 32, 33)


def _retry_win_io(fn, *, attempts: int = 12, base_delay: float = 0.08):  # noqa: ANN001, ANN202
    """Retry brief Windows file/directory lock errors (AV real-time scans, Search Indexer)."""
    for attempt in range(attempts):
        try:
            return fn()
        except OSError as exc:
            if sys.platform != "win32" or not _is_win_transient_lock(exc) or attempt + 1 >= attempts:
                raise
            time.sleep(min(0.6, base_delay * (1.45 ** attempt)))
    raise AssertionError("unreachable")


def _rmtree(path: Path, *, ignore_errors: bool = False) -> None:
    if not path.exists() and not path.is_symlink():
        return
    try:
        _retry_win_io(lambda: shutil.rmtree(path))
    except OSError:
        if not ignore_errors:
            raise


def _move_replace(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists() or dst.is_symlink():
        if dst.is_dir() and not dst.is_symlink():
            _rmtree(dst)
        else:
            _retry_win_io(dst.unlink)
    _retry_win_io(lambda: shutil.move(str(src), str(dst)))


def _write_eb_config(cfg_path: Path, *, out_dir: Path, res_dir: Path | None) -> Path:
    base_cfg = json.loads((APP / "package.json").read_text(encoding="utf-8")).get("build", {})
    cfg = dict(base_cfg)
    cfg["extends"] = None
    cfg["directories"] = {
        **dict(cfg.get("directories", {})),
        "output": str(out_dir.resolve()),
    }
    if res_dir is not None:
        cfg["extraResources"] = [{"from": str(res_dir.resolve()), "to": ".", "filter": ["**/*"]}]
    else:
        cfg["extraResources"] = []
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return cfg_path


def _remove_old_mac_bundle(dist: Path, arch: str) -> None:
    """Older builds left a launchable copy in dist. Never follow it outside the build tree."""
    bundle = unpacked_dir_for(dist, arch, mac=True)
    if dist.is_symlink() or bundle.parent.is_symlink() or bundle.is_symlink():
        return
    if bundle.is_dir():
        shutil.rmtree(bundle)
        if not any(bundle.parent.iterdir()):
            bundle.parent.rmdir()


def build_modules(resources: Path, version: str, arch: str) -> None:
    """Use the final packaged resources, including macOS nested signatures, as the source."""
    key = Path(os.environ.get("NEOS75_SIGNING_KEY") or Path.home() / ".config/neos75screen/signing/update.pem")
    platform = "darwin" if MAC else "win32"
    stem = f"Neos75Screen-{version}-{platform}-{arch}"
    if not key.is_file():
        # A previous build with the same version must not be published alongside this installer.
        (APP / "dist" / f"{stem}-modules.txt").unlink(missing_ok=True)
        step("No release signing key, building full installers only")
        return
    electron = json.loads((APP / "node_modules/electron/package.json").read_text(encoding="utf-8"))["version"]
    with tempfile.TemporaryDirectory(dir=BUILD) as temp:
        prefix = Path(temp) / stem
        packed = json.loads(subprocess.check_output([
            sys.executable, "-I", "-B", "-S", APP / "shell/payload.py", "indexed-pack", resources, prefix,
        ]))
        manifest = Path(f"{prefix}-modules.txt")
        manifest.write_text(json.dumps(dict(schema=1, version=version, platform=platform, arch=arch,
                                             electron=electron, **packed)), encoding="utf-8")
        run(["node", ROOT / "tools/update_key.cjs", "sign", manifest])
        with _DIST_LOCK:
            for name in [*packed["modules"], "files"]:
                archive = Path(f"{prefix}-{name}.n75")
                _move_replace(archive, APP / "dist" / archive.name)
            _move_replace(manifest, APP / "dist" / manifest.name)


def installer(
    version: str,
    arch: str | None = None,
    *,
    res_dir: Path | None = None,
    out_dir: Path | None = None,
) -> Path:
    norm = normalize_arch(arch) if arch else ("arm64" if MAC else "x64")
    step(f"Installer (electron-builder, {norm})")
    eb_cmd = _electron_builder_cmd()
    dist = APP / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    staged_res = res_dir or RES
    work_out = out_dir or (APP / f"dist-{norm}")
    if work_out.exists():
        _rmtree(work_out)

    if MAC:
        out_dmg = APP / f"dist-{norm}-dmg"
        out_zip = APP / f"dist-{norm}-zip"
        for d in (out_dmg, out_zip):
            if d.exists():
                _rmtree(d)
        cfg_dir = _write_eb_config(CACHE / f"eb-{norm}-dir.json", out_dir=work_out, res_dir=staged_res)
        cfg_dmg = _write_eb_config(CACHE / f"eb-{norm}-dmg.json", out_dir=out_dmg, res_dir=None)
        cfg_zip = _write_eb_config(CACHE / f"eb-{norm}-zip.json", out_dir=out_zip, res_dir=None)
        try:
            run([*eb_cmd, "--mac", "dir", f"--{norm}", "--publish", "never", "--config", cfg_dir], cwd=APP)
            bundle = unpacked_dir_for(work_out, norm, mac=True)

            def _pack_dmg() -> None:
                run([*eb_cmd, "--mac", "dmg", f"--{norm}", "--prepackaged", bundle, "--publish", "never", "--config", cfg_dmg], cwd=APP)

            def _pack_zip() -> None:
                run([*eb_cmd, "--mac", "zip", f"--{norm}", "--prepackaged", bundle, "--publish", "never", "--config", cfg_zip], cwd=APP)

            def _verify_mac() -> None:
                verify_slim_bundle(bundle)
                verify_bundle_arch(bundle, norm)
                smoke(bundle / "Contents/Resources", arch=norm, verify_arch=False)

            with ThreadPoolExecutor(max_workers=3) as pool:
                futs = [pool.submit(fn) for fn in (_pack_dmg, _pack_zip, _verify_mac)]
                for fut in futs:
                    fut.result()

            dmg_name = f"Neos75Screen-{version}-{norm}.dmg"
            zip_name = f"Neos75Screen-{version}-{norm}.zip"
            dmg_src = out_dmg / dmg_name
            zip_src = out_zip / zip_name
            for artifact in (dmg_src, zip_src):
                if not artifact.is_file():
                    raise RuntimeError(f"missing installer artifact: {artifact}")
            with ThreadPoolExecutor(max_workers=2) as pool:
                dmg_check = pool.submit(run, ["hdiutil", "verify", "-quiet", dmg_src])
                zip_check = pool.submit(run, ["unzip", "-tq", zip_src])
                dmg_check.result()
                zip_check.result()
            build_modules(bundle / "Contents/Resources", version, norm)
            with _DIST_LOCK:
                _move_replace(dmg_src, dist / dmg_name)
                _move_replace(zip_src, dist / zip_name)
                for extra_dir in (out_dmg, out_zip):
                    for bm in extra_dir.glob("*.blockmap"):
                        _move_replace(bm, dist / bm.name)
            # Leave the new .app in work_out for the finally block, out of Finder's app list.
            _remove_old_mac_bundle(dist, norm)
            return dist / dmg_name
        finally:
            for p in (cfg_dir, cfg_dmg, cfg_zip):
                p.unlink(missing_ok=True)
            for d in (work_out, out_dmg, out_zip):
                shutil.rmtree(d, ignore_errors=True)

    cfg_win = _write_eb_config(CACHE / f"eb-{norm}-win.json", out_dir=work_out, res_dir=staged_res)
    try:
        run([*eb_cmd, "--win", "nsis", f"--{norm}", "--publish", "never", "--config", cfg_win], cwd=APP)
        unpacked = unpacked_dir_for(work_out, norm, mac=False)
        with ThreadPoolExecutor(max_workers=3) as pool:
            futs = [
                pool.submit(verify_slim_bundle, unpacked),
                pool.submit(verify_bundle_arch, unpacked, norm),
                pool.submit(smoke, unpacked / "resources", norm, verify_arch=False),
            ]
            for fut in futs:
                fut.result()
        exe_name = windows_installer_name(version, norm)
        exe_src = work_out / exe_name
        bm_src = work_out / f"{exe_name}.blockmap"
        if not exe_src.is_file():
            raise RuntimeError(f"missing installer artifact: {exe_src}")
        if not bm_src.is_file():
            raise RuntimeError(f"missing installer blockmap: {bm_src}")
        build_modules(unpacked / "resources", version, norm)
        with _DIST_LOCK:
            _move_replace(unpacked, dist / unpacked.name)
            _move_replace(exe_src, dist / exe_name)
            _move_replace(bm_src, dist / bm_src.name)
        return dist / exe_name
    finally:
        cfg_win.unlink(missing_ok=True)
        _rmtree(work_out, ignore_errors=True)


def _stage_arch(
    app_version: str,
    arch: str,
    prebuilt: dict | None,
    *,
    stage_only: bool = False,
    wheel_dir: Path | None = None,
    res_dir: Path | None = None,
    sdk_wheel: Path | None = None,
    media_remote_dir: Path | None = None,
    sync_fonts: bool = True,
    run_icon: bool = True,
    run_smoke: bool = True,
) -> None:
    target_res = res_dir or RES
    if target_res.exists():
        _rmtree(target_res)   # retries brief AV locks, still fails loudly when a file is genuinely in use
    target_res.mkdir(parents=True)
    if stage_only:
        if MAC:
            run([sys.executable, ROOT / "tools/build_mac_helper.py", "--arch", arch, "--packaged",
                 "--output", target_res / "helpers/Neos75Helper"])
            run([sys.executable, ROOT / "tools/build_media_remote.py", "--output", target_res / "helpers/media-remote"])
            mac_runtime(arch)
        else:
            py_ver = venv_version()
            python_runtime(py_ver, arch)
            site_packages(py_ver, arch, wheel_dir=wheel_dir)
        design()
        flasher_bundle(prebuilt, stage_only=stage_only, arch=arch)
        build_info(app_version, arch)
        if run_icon:
            icon()
        if run_smoke:
            smoke(target_res, arch=arch)
        return

    if MAC:
        def _stage_media_remote() -> None:
            dst = target_res / "helpers/media-remote"
            if media_remote_dir is not None and media_remote_dir.is_dir():
                shutil.copytree(media_remote_dir, dst, symlinks=True)
            else:
                run([sys.executable, ROOT / "tools/build_media_remote.py", "--output", dst])

        tasks = [
            lambda: run([sys.executable, ROOT / "tools/build_mac_helper.py", "--arch", arch, "--packaged",
                         "--output", target_res / "helpers/Neos75Helper"]),
            _stage_media_remote,
            lambda: mac_runtime(arch, res_dir=target_res, sdk_wheel=sdk_wheel),
            lambda: design(res_dir=target_res, sync_fonts=sync_fonts),
            lambda: flasher_bundle(prebuilt, stage_only=False, arch=arch, res_dir=target_res),
        ]
    else:
        py_ver = venv_version()

        def _stage_win_python() -> None:
            python_runtime(py_ver, arch, res_dir=target_res)
            site_packages(py_ver, arch, res_dir=target_res, wheel_dir=wheel_dir, sdk_wheel=sdk_wheel)

        tasks = [
            _stage_win_python,
            lambda: design(res_dir=target_res, sync_fonts=sync_fonts),
            lambda: flasher_bundle(prebuilt, stage_only=False, arch=arch, res_dir=target_res),
        ]

    with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        for fut in [pool.submit(fn) for fn in tasks]:
            fut.result()

    build_info(app_version, arch, res_dir=target_res)
    if run_icon:
        icon()
    if run_smoke:
        smoke(target_res, arch=arch)
    else:
        _verify_resources_arch(target_res, arch, mac=MAC)


def _prepare_shared_inputs(
    arches: tuple[str, ...],
    prebuilt: dict | None,
    *,
    wheel_dir: Path | None,
) -> tuple[dict | None, Path | None, Path | None]:
    """Build/download inputs shared across architectures once, concurrently."""
    step(f"Preparing shared build inputs ({', '.join(arches)}, {_cpu_jobs()} CPU threads)")
    sdk_wheel_dir = CACHE / "sdk-wheel"
    media_remote_cache = CACHE / "media-remote"
    prebuilt_cache = CACHE / "prebuilt-compiled"

    def _prep_prebuilt() -> dict | None:
        if prebuilt is not None:
            return prebuilt
        try:
            make_patch.compiler()
        except ValueError as exc:
            raise RuntimeError(f"{exc}。请传入 --prebuilt-dir DIR，或安装 Arm GNU 14.3.Rel1。") from exc
        if prebuilt_cache.exists():
            shutil.rmtree(prebuilt_cache)
        make_patch.build_all_releases(prebuilt_cache)
        return load_prebuilt_bundle(prebuilt_cache)

    def _prep_media_remote() -> Path | None:
        if not MAC:
            return None
        run([sys.executable, ROOT / "tools/build_media_remote.py", "--output", media_remote_cache])
        return media_remote_cache

    def _prep_win_shared() -> None:
        with _cache_lock(ZADIG_FILENAME):
            _download_verified(ZADIG_URL, CACHE / ZADIG_FILENAME, ZADIG_SHA256)
        if "arm64" in arches:
            with ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(_download_win_arm64_libusb_cache)
                f2 = pool.submit(ensure_win_arm64_qmk_via_api_wheel, wheel_dir)
                f1.result()
                f2.result()

    with ThreadPoolExecutor(max_workers=5) as pool:
        f_fonts = pool.submit(run, [sys.executable, ROOT / "tools/sync_fonts.py"])
        f_icon = pool.submit(icon)
        f_wheel = pool.submit(_build_sdk_wheel, sdk_wheel_dir)
        f_prebuilt = pool.submit(_prep_prebuilt)
        f_platform = pool.submit(_prep_media_remote if MAC else _prep_win_shared)
        f_fonts.result()
        f_icon.result()
        sdk_wheel = f_wheel.result()
        resolved_prebuilt = f_prebuilt.result()
        media_dir = f_platform.result() if MAC else None
        if not MAC:
            f_platform.result()
    return resolved_prebuilt, sdk_wheel, media_dir


def _download_win_arm64_libusb_cache() -> None:
    with _cache_lock(LIBUSB_WHEEL_NAME):
        _download_verified(LIBUSB_WHEEL_URL, CACHE / LIBUSB_WHEEL_NAME, LIBUSB_WHEEL_SHA256)


def main() -> None:
    t0 = time.perf_counter()
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--arch", choices=("all", "x64", "arm64"),
                    help="target CPU architecture (default: all supported arches for full builds, host arch for --stage-only)")
    ap.add_argument("--prebuilt-dir", type=Path, metavar="DIR",
                    help="bundle validated release runtimes for every supported target without compiling")
    ap.add_argument("--wheel-dir", type=Path, metavar="DIR",
                    help="directory containing prebuilt cross-arch wheels (e.g. qmk_via_api-*-win_arm64.whl)")
    ap.add_argument("--stage-only", action="store_true", help="prepare app/build/resources, no installer")
    ap.add_argument("--smoke-only", nargs="?", const="", metavar="DIR",
                    help="run only the clean-environment smoke check on DIR (default: win-unpacked/resources or build/resources)")
    args = ap.parse_args()
    if sys.platform not in ("win32", "darwin"):
        sys.exit("build the installer on Windows or macOS")
    source = args.prebuilt_dir or os.environ.get("NEOS75_PREBUILT")
    # Snapshot validated inputs before replacing staging, including inputs from a previous stage.
    prebuilt = load_prebuilt_bundle(Path(source)) if source else None
    wheel_dir_raw = args.wheel_dir or os.environ.get("NEOS75_WHEEL_DIR")
    wheel_dir = Path(wheel_dir_raw).expanduser().resolve() if wheel_dir_raw else None
    if args.smoke_only is not None:
        if args.smoke_only:
            target_res = Path(args.smoke_only).expanduser().resolve()
        else:
            unpacked = APP / "dist/win-unpacked/resources"
            target_res = unpacked if (not MAC and unpacked.is_dir()) else RES
        if not target_res.is_dir():
            sys.exit(f"resources directory not found: {target_res}")
        smoke(target_res, arch=args.arch if args.arch and args.arch != "all" else None)
        print("\nCLEAN SMOKE: PASS")
        return
    if not VENV_PY.is_file():
        sys.exit(f"development Python not found at {VENV_PY}")
    app_version = json.loads((APP / "package.json").read_text(encoding="utf-8"))["version"]
    try:
        pre_name = prerelease_channel_name(app_version)
        arches = resolve_build_arches(args.arch, platform_name=sys.platform, stage_only=args.stage_only)
    except ValueError as exc:
        sys.exit(str(exc))
    if pre_name is not None and pre_name not in SUPPORTED_PRERELEASE_CHANNELS:
        sys.exit(
            f"unsupported prerelease version {app_version!r}: use -beta.N (e.g. 1.8.0-beta.1) "
            "so electron-updater can smoothly upgrade from beta to stable"
        )
    if args.stage_only and len(arches) > 1:
        sys.exit("--stage-only targets a single architecture; pass --arch x64 or --arch arm64")

    if args.stage_only:
        arch = arches[0]
        step(f"=== Staging target: {'macOS' if MAC else 'Windows'} {arch} (v{app_version}) ===")
        _stage_arch(app_version, arch, prebuilt, stage_only=True, wheel_dir=wheel_dir)
        print(f"\nstaged ({arch}): {RES}")
        return

    try:
        prebuilt, sdk_wheel, media_remote_dir = _prepare_shared_inputs(arches, prebuilt, wheel_dir=wheel_dir)
    except RuntimeError as exc:
        sys.exit(str(exc))

    def _build_one_arch(arch: str) -> tuple[str, Path]:
        step(f"=== Building target: {'macOS' if MAC else 'Windows'} {arch} (v{app_version}) ===")
        arch_res = BUILD / f"resources-{arch}"
        arch_out = APP / f"dist-{arch}"
        try:
            _stage_arch(
                app_version,
                arch,
                prebuilt,
                stage_only=False,
                wheel_dir=wheel_dir,
                res_dir=arch_res,
                sdk_wheel=sdk_wheel,
                media_remote_dir=media_remote_dir,
                sync_fonts=False,
                run_icon=False,
                run_smoke=False,
            )
            return arch, installer(app_version, arch, res_dir=arch_res, out_dir=arch_out)
        finally:
            _rmtree(arch_res, ignore_errors=True)

    try:
        with ThreadPoolExecutor(max_workers=len(arches)) as pool:
            built_outputs = list(pool.map(_build_one_arch, arches))
    except RuntimeError as exc:
        sys.exit(str(exc))

    elapsed = time.perf_counter() - t0
    kind_label = f"PRE-RELEASE ({pre_name})" if pre_name is not None else "STABLE RELEASE"
    if MAC:
        assets = expected_mac_release_assets(APP / "dist", app_version, arches)
        print(f"\nmacOS installers [{kind_label}] ({', '.join(arches)}, built in {elapsed:.1f}s):")
        for asset in assets:
            print(f"  - {asset} ({asset.stat().st_size / 1e6:.1f} MB)")
    else:
        write_windows_update_manifests(APP / "dist", app_version, arches)
        primary_arch = "x64" if "x64" in arches else arches[0]
        primary_unpacked_res = unpacked_dir_for(APP / "dist", primary_arch, mac=False) / "resources"
        try:
            verify_updater_artifacts(APP / "dist", primary_unpacked_res, app_version, arches=arches)
        except RuntimeError as exc:
            sys.exit(str(exc))
        verified_ymls = f"latest.yml + {pre_name}.yml" if pre_name is not None else "latest.yml"
        print(f"   ok: app-update.yml, {verified_ymls} (multi-arch SHA-512 & size) and .blockmap verified", flush=True)
        assets = expected_windows_release_assets(APP / "dist", app_version, arches)
        print(f"\nWindows release assets [{kind_label}] ({', '.join(arches)}, built in {elapsed:.1f}s, upload all {len(assets)} to GitHub Release v{app_version}):")
        for asset in assets:
            print(f"  - {asset} ({asset.stat().st_size / 1e6:.1f} MB)")
    if pre_name is not None:
        print(f"\nIMPORTANT: v{app_version} is a pre-release — ALWAYS publish with --prerelease (never as Latest):")
    print("  python tools/release.py publish            # preview & verify gh release command")
    print("  python tools/release.py publish --execute  # create release (or add --upload-only for 2nd OS)")


if __name__ == "__main__":
    main()
