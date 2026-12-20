"""One-click auto-detecting screen firmware patcher & restorer for AULA Neos75.

Automates the full safe workflow while keeping every hardware safety guard intact:
  1. Pre-check CLI args & Arm GNU toolchain (before touching USB/HID) and pause `neos75d`
     (confirming the device is released before proceeding)
  2. Probe the unique verified FF60:61 screen HID (5542:0001) or DFU (5542:1000)
  3. Enter DFU safely on that exact verified HID interface (allow-listed `13 02` packet) with
     use Windows inbox WinUSB on driver errors only
  4. Read-only dump bootloader/app/config, validate/isolate permanent stock backup atomically
     (binding bootloader, app SHA-256, config, and manifest; never overwriting an existing backup)
  5. Auto-detect stock firmware build (factory Sep 6 2026 23:18:16 OR Aula Hub cloud Sep 6 2026
     20:47:09) + known bootloader stable fingerprint; upgrade-from-patch requires compatible
     bootloader (tolerating the normal 0x7F00..0x7F0F trial row) AND exact match against known
     patch digests
  6. Compile matching patch via `firmware/make_patch.py`, verify the selected variant's pinned
     SHA-256, re-verify backup on disk, require explicit confirmation, flash app-only with exact
     erase/manifest boundary tracking (`tools/flash.py`), auto-restore on the same device ONLY if
     an erase was actually attempted and readback was not yet verified, enforce 20 s silent boot on
     ALL exit paths (normal, restore, rollback, error), and verify HELLO flags and variant.
     For release installs, keep the renderer stopped and recheck after the trial window.

Usage:
    firmware/.venv/Scripts/python -B tools/patch_screen.py              # auto-detect & flash
    firmware/.venv/Scripts/python -B tools/patch_screen.py --verify-display  # wait for boot, verify existing pages, no flash
    firmware/.venv/Scripts/python -B tools/patch_screen.py --restore    # restore stock firmware
    firmware/.venv/Scripts/python -B tools/patch_screen.py --dry-run    # offline build + flash plan
    firmware/.venv/Scripts/python -B tools/patch_screen.py --dry-run --ep0-bench  # experimental HID benchmark
    firmware/.venv/Scripts/python -B tools/patch_screen.py --dry-run --ep0-lab    # adds a 1024-byte Feature report
    firmware/.venv/Scripts/python -B tools/patch_screen.py --dry-run --ep0-wide   # adds a 2048-byte Feature report
    firmware/.venv/Scripts/python -B tools/patch_screen.py --dry-run --ep0-bulk   # composite HID + USB Bulk
    firmware/.venv/Scripts/python -B tools/patch_screen.py --dry-run --dual-hid   # legacy V5 dual HID experiment
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, replace
from datetime import datetime
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import queue
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import zipfile
import zlib

REPO = Path(__file__).resolve().parents[1]
for extra in (REPO / 'firmware', REPO / 'tools', REPO / 'sdk' / 'src'):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

import dfu_ops
import screen_driver
from dfu_ops import (acquire_win_mutex as _acquire_win_mutex, aula_hub_running as _aula_hub_running,
                     check_dfu_identity as _check_dfu_identity, dfu_identity as _dfu_identity,
                     release_win_mutex as _release_win_mutex)
from enter_dfu import enter_dfu_via_hid, unique_screen_path
import flash as dfu_flash  # noqa: E402
import fw_bundle  # noqa: E402
import make_patch  # noqa: E402

LATEST_FLAGS = 255
LATEST_PATCH_VERSION = make_patch.PATCH_VERSION
LATEST_FLAGS2 = make_patch.RELEASE_FLAGS2
# Record exact release images only. Verification of an earlier patch on the
# same stock target does not establish hardware coverage for the current one.
HARDWARE_VERIFIED_RELEASES: frozenset[str] = frozenset()
EP0_FLAG_MASK = 0x7C0  # HELLO.flags2 bits 6..10
EP0_VARIANT_FLAGS = {'ep0': 0x7F, 'lab': 0xFF, 'wide': 0x1FF, 'bulk': 0x3FF, 'dual': 0x43F}
EP0_VARIANT_LABELS = {'ep0': 'EP0 测速实验', 'lab': 'EP0 Lab 测速实验', 'wide': 'EP0 Wide 测速实验',
                      'bulk': 'USB Bulk 测速实验', 'dual': '双通道 HID 实验'}
EP0_FEATURE_BYTES = {'lab': 1024, 'wide': 2048, 'bulk': 2048, 'dual': 2048}
OFFICIAL_CLOUD_STOCK_TARGET = 'cloud_20260906_2047'
BASELINE_TARGETS = (OFFICIAL_CLOUD_STOCK_TARGET, 'beta_20261111_0021')
SCREEN_MODEL = 'ZG06_2.31_V2.0'
OFFICIAL_CLOUD_STOCK_URL = 'https://hubapi.aulacn.com/user/BIN/getFile/420'
# When AULA publishes a newer screen firmware on official CDN (with `Target.cdn_url` populated),
# setting `OFFICIAL_UPGRADE_TARGET` enables seamless one-click base upgrade for older-firmware users
# (both stock and already-patched) while preserving their original stock backup for rollback.
OFFICIAL_UPGRADE_TARGET: str | None = None
OFFICIAL_CLOUD_MAX_BYTES = 1024 * 1024


def active_upgrade_target() -> make_patch.Target | None:
    """Return the configured CDN base-upgrade target when both enabled and carrying a CDN URL."""
    if not OFFICIAL_UPGRADE_TARGET:
        return None
    target = make_patch.target_by_name(OFFICIAL_UPGRADE_TARGET)
    return target if target.cdn_url else None


def _trial_notice(variant: str | None) -> str:
    if variant is None:
        return ('无需发送图像。固件须运行满 60 秒且 GUI 回调达到 1000 次，支持双通道的版本还需等待通道空闲。'
                '请继续保持通电，首次启动后至少 2 分钟内不要拔插。')
    if variant == 'dual':
        return ('双通道 HID 实验固件须在本次上电后成功显示至少一帧双通道图像，'
                '运行满 60 秒且 GUI 回调达到 1000 次后才会确认试运行。')
    channel = 'USB Bulk' if variant == 'bulk' else 'EP0'
    return (f'{channel} 测速实验固件须在本次上电后首次测速成功（仅用 {channel}，至少 64 个 64 字节包且 CRC 一致），'
            '运行满 60 秒且 GUI 回调达到 1000 次后才会确认试运行。')


BOOT_WAIT_S = 20
# Count from a working HELLO, not from USB manifestation. V6 cannot report the
# persistent trial flag. Two replies establish liveness, not flash confirmation.
RELEASE_OBSERVE_S = 65
RECONNECT_WAIT_S = 190
SERVICE_CONNECT_S = 105  # the service can wait 85 s on a protected reconnect
FIRST_FRAME_S = 35
DISPLAY_OBSERVE_S = 10
DISPLAY_RELEASES = make_patch.RELEASES
DFU_WAIT_HINT = ('请保持有线供电，暂勿重刷或拔插。若停在 DFU Bootloader，请静置约 3 分钟，'
                 '恢复正常画面后继续通电至少 2 分钟。若仍停留或反复回到升级模式，请保留运行日志和原厂备份。')
DFU_WAIT_S = 30 if sys.platform == 'win32' else 15
DEFAULT_BACKUP_DIR = Path(os.environ.get('NEOS75_BACKUP') or Path.home() / 'Tools' / 'aula_neos75_backup')

ARM_GCC_URL = (
    'https://developer.arm.com/-/media/Files/downloads/gnu/14.3.rel1/binrel/'
    'arm-gnu-toolchain-14.3.rel1-mingw-w64-x86_64-arm-none-eabi.zip'
)
ARM_GCC_SHA256 = '864c0c8815857d68a1bbba2e5e2782255bb922845c71c97636004a3d74f60986'

BACKUP_FILES = (
    ('bootloader_0000_8000.bin', dfu_flash.BASE),
    ('app_8000_7F000.bin', dfu_flash.LIMIT - dfu_flash.BASE),
    ('config_7F000_80000.bin', dfu_flash.SECTOR),
)


class _LogCaptureStream(io.TextIOBase):
    """Redirect plain `print()` calls into structured JSONL `log` events in `--gui-json` mode."""
    def __init__(self, emit_fn):  # noqa: ANN001
        self._emit = emit_fn
        self._buf = ''

    def write(self, s: str) -> int:
        if not s:
            return 0
        self._buf += s
        while '\n' in self._buf:
            line, self._buf = self._buf.split('\n', 1)
            text = line.rstrip('\r')
            if text.strip():
                self._emit({'type': 'log', 'level': 'info', 'text': text})
        return len(s)

    def flush(self) -> None:
        if self._buf.strip():
            self._emit({'type': 'log', 'level': 'info', 'text': self._buf.rstrip('\r')})
            self._buf = ''


class CancelledByUser(RuntimeError):
    """Raised when the user cooperatively cancels a flasher job before any erase has started."""


class DisplayUnverified(RuntimeError):
    """A safe-to-show reason why startup or live display could not be verified."""


class DfuConnectionTimeout(RuntimeError):
    """The upgrade interface never became available, before backup or writing."""


class UnknownStockFirmwareError(ValueError):
    """Raised ONLY when device flash is genuinely an unrecognized stock build (not a corrupted/unregistered patch or backup error)."""


class GuiBridge:
    """Structured newline-delimited JSON bridge between `patch_screen.py` and the Electron desktop UI.

    Resilient to broken stdout pipes: if the parent GUI exits unexpectedly mid-flash, logging/progress
    writes degrade silently to no-ops so verified flashing, rollback, and 20 s silence complete safely.
    """
    def __init__(self, raw_out, raw_in):  # noqa: ANN001
        self._out = raw_out
        self._in = raw_in
        self._seq = 0
        self._broken = False
        self._emit_lock = threading.Lock()
        self._cancel = threading.Event()
        self._replies: queue.Queue[dict | None] = queue.Queue()
        self._reader = threading.Thread(target=self._read_loop, name='gui-stdin', daemon=True)
        self._reader.start()

    def _read_loop(self) -> None:
        try:
            while True:
                line = self._in.readline()
                if not line:
                    self._replies.put(None)
                    return
                try:
                    msg = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                if isinstance(msg, dict):
                    if msg.get('type') == 'cancel':
                        self._cancel.set()
                        self._replies.put({'id': None, 'action': 'cancel'})
                    else:
                        self._replies.put(msg)
        except Exception:  # noqa: BLE001
            self._cancel.set()
            self._replies.put(None)

    def check_cancelled(self) -> None:
        if self._cancel.is_set():
            raise CancelledByUser('用户已取消操作（未擦写设备）。')

    def emit(self, event: dict) -> None:
        if self._broken:
            return
        with self._emit_lock:
            if self._broken:
                return
            try:
                self._out.write(json.dumps(event, ensure_ascii=False) + '\n')
                self._out.flush()
            except (BrokenPipeError, OSError, ValueError):
                self._broken = True

    def step(self, n: int, total: int, title: str) -> None:
        self.emit({'type': 'step', 'step': n, 'total': total, 'title': title})

    def progress(self, phase: str, percent: float, detail: str = '') -> None:
        pct = max(0.0, min(100.0, float(percent)))
        self.emit({'type': 'progress', 'phase': phase, 'percent': round(pct, 1), 'detail': detail})

    def prompt(self, kind: str, title: str, message: str, details: dict | None = None) -> str:
        if self._cancel.is_set() or self._broken:
            return 'cancel'
        self._seq += 1
        pid = f'p{self._seq}'
        self.emit({
            'type': 'prompt',
            'id': pid,
            'kind': kind,
            'title': title,
            'message': message,
            'details': details or {},
        })
        while True:
            msg = self._replies.get()
            if msg is None:
                self._cancel.set()
                return 'cancel'
            if msg.get('id') is None and msg.get('action') == 'cancel':
                return 'cancel'
            if msg.get('id') == pid:
                return str(msg.get('action') or 'cancel').strip().lower()

    def done(self, mode: str, summary: str, backup_dir: Path | str | None = None,
             info: dict | None = None, **details) -> None:
        self.emit({
            **details,
            'type': 'done',
            'mode': mode,
            'summary': summary,
            'backup_dir': str(backup_dir) if backup_dir else None,
            'info': {k: v for k, v in (info or {}).items() if k != 'path'},
        })

    def error(self, message: str, backup_dir: Path | None = None, *, code: str | None = None) -> None:
        self.emit({
            'type': 'error',
            'code': code,
            'message': message,
            'backup_dir': str(backup_dir) if backup_dir else None,
        })


_GUI: GuiBridge | None = None


def _checkpoint(phase: str, **data) -> None:
    """Machine-readable milestones without device paths, serial numbers or user files."""
    if _GUI is not None and hasattr(_GUI, 'emit'):
        _GUI.emit(dict(type='checkpoint', phase=phase, **data))


def _record_reply(phase: str, info: dict | None) -> None:
    """Keep the actual reply for diagnosis even if it fails validation."""
    reply = info or {}
    _checkpoint(phase, build=reply.get('build'), version=reply.get('patch_version'),
                flags=reply.get('flags'), flags2=reply.get('flags2'), realtime=reply.get('realtime'))


@dataclass
class FlashOutcome:
    reboot_triggered: bool = False
    manifest_warning: str | None = None


def step(n: int, total: int, title: str) -> None:
    if _GUI is not None:
        _GUI.step(n, total, title)
    else:
        print(f'\n[{n}/{total}] {title}', flush=True)


def _emit_progress(phase: str, percent: float, detail: str = '') -> None:
    if _GUI is not None:
        _GUI.progress(phase, percent, detail)


def _toolchain_ready(tc_dir: Path) -> bool:
    return all((tc_dir / 'bin' / make_patch.tool_name(tool)).is_file() for tool in ('gcc', 'nm', 'objcopy'))


def screen_driver_mismatch() -> str | None:
    """Keep standalone probes on other platforms independent of the Windows SDK module."""
    if sys.platform != 'win32':
        return None
    from neos75screen import _windows_usb
    return _windows_usb.screen_driver_mismatch()


def _check_cancelled() -> None:
    if _GUI is not None:
        _GUI.check_cancelled()


def _identify_device_app_target(device_app: bytes) -> make_patch.Target | None:
    """Identify which known target `device_app` belongs to (stock or registered patch), or None if unknown."""
    try:
        t, _ = make_patch.check_input(device_app)
        return t
    except ValueError:
        pass
    if len(device_app) != make_patch.APP_SIZE:
        return None
    for t in make_patch.TARGETS:
        if make_patch.ep0_slots(device_app, t):
            return t
        for known_len, known_sha in t.known_patch_images:
            if (known_len <= len(device_app)
                    and digest(device_app[:known_len]) == known_sha
                    and device_app[known_len:] == b'\xff' * (len(device_app) - known_len)):
                return t
    return None


def _safe_extract_zip(zf: zipfile.ZipFile, dest_dir: Path) -> None:
    dest_root = dest_dir.resolve()
    members = zf.infolist()
    total = max(1, len(members))
    last_emit = 0.0
    for idx, info in enumerate(members, 1):
        _check_cancelled()
        out_path = (dest_root / info.filename).resolve()
        if not out_path.is_relative_to(dest_root):
            raise ValueError(f'压缩包路径越界：{info.filename}')
        zf.extract(info, dest_root)
        now = time.monotonic()
        if idx == total or now - last_emit >= 0.2:
            last_emit = now
            _emit_progress('extract', idx * 100.0 / total, f'正在解压编译工具链（{idx}/{total}）…')


def _toolchain_file_op(operation: str, source: Path, destination: Path | None = None, *,
                       cancellable: bool = True) -> None:
    """Delete a cache file or rename a staged path, allowing transient Windows sharing conflicts."""
    delays = (0.1, 0.25, 0.5)
    for attempt in range(len(delays) + 1):
        try:
            if destination is None:
                source.unlink(missing_ok=True)
            else:
                source.replace(destination)
            return
        except OSError as exc:
            busy = (isinstance(exc, PermissionError) or getattr(exc, 'winerror', None) in (5, 32)
                    or exc.errno in (errno.EACCES, errno.EBUSY))
            if not busy or attempt == len(delays):
                paths = str(source) if destination is None else f'{source} → {destination}'
                hint = '。文件或目录可能被安全软件或其他进程占用，请检查占用和访问权限。' if busy else ''
                raise RuntimeError(f'{operation}失败（{paths}）：{exc}{hint}') from exc
            time.sleep(delays[attempt])
            if cancellable:
                _check_cancelled()


def _download_toolchain(zip_path: Path) -> None:
    req = urllib.request.Request(ARM_GCC_URL, headers={'User-Agent': 'Neos75Screen-Flasher/1.3'})
    h = hashlib.sha256()
    downloaded = 0
    last_emit = 0.0
    part_path = None
    try:
        try:
            with (urllib.request.urlopen(req, timeout=60) as resp,
                  tempfile.NamedTemporaryFile(dir=zip_path.parent, prefix='arm_gcc_', suffix='.part',
                                              delete=False) as out_f):
                part_path = Path(out_f.name)
                total_bytes = int(resp.headers.get('Content-Length') or 0)
                while chunk := resp.read(256 * 1024):
                    _check_cancelled()
                    out_f.write(chunk)
                    h.update(chunk)
                    downloaded += len(chunk)
                    now = time.monotonic()
                    if now - last_emit >= 0.2 or (total_bytes and downloaded >= total_bytes):
                        last_emit = now
                        mb_done = downloaded / (1024 * 1024)
                        if total_bytes > 0:
                            mb_tot = total_bytes / (1024 * 1024)
                            pct = downloaded * 100.0 / total_bytes
                            _emit_progress('download', pct, f'正在下载官方 Arm 编译工具链：{mb_done:.1f} / {mb_tot:.1f} MB')
                        else:
                            _emit_progress('download', 50.0, f'正在下载官方 Arm 编译工具链：{mb_done:.1f} MB')
        except CancelledByUser:
            raise
        except Exception as exc:
            raise RuntimeError(f'下载 Arm 编译工具链失败：{exc}') from exc
        actual = h.hexdigest()
        if actual != ARM_GCC_SHA256:
            raise ValueError(f'Arm 工具链 SHA-256 校验失败：{actual} != {ARM_GCC_SHA256}')
        _toolchain_file_op('发布工具链 ZIP 缓存', part_path, zip_path)
    except BaseException:
        if part_path is not None:
            try:
                part_path.unlink(missing_ok=True)
            except OSError as cleanup_error:
                print(f'  清理下载临时文件失败（{part_path}）：{cleanup_error}', flush=True)
        raise


def ensure_toolchain_ready() -> Path:
    """Ensure Arm GNU 14.3.Rel1 toolchain exists at `make_patch.toolchain_dir()`, downloading & SHA-256
    verifying it automatically on first use (Windows only)."""
    tc_dir = make_patch.toolchain_dir()
    if _toolchain_ready(tc_dir):
        return make_patch.compiler()
    if sys.platform != 'win32':
        return make_patch.compiler()

    mutex = _acquire_win_mutex('Local\\Neos75PatchSetupLock')
    try:
        if _toolchain_ready(tc_dir):
            return make_patch.compiler()
        tmp_parent = tc_dir.parent / '.toolchain_tmp'
        tmp_parent.mkdir(parents=True, exist_ok=True)
        zip_path = tmp_parent / 'arm-gnu-toolchain-14.3.rel1.zip'

        need_download = True
        if zip_path.is_file():
            print('  检测到本地缓存的 Arm 工具链压缩包，正在校验 SHA-256…', flush=True)
            h = hashlib.sha256()
            with zip_path.open('rb') as f:
                while chunk := f.read(1024 * 1024):
                    h.update(chunk)
            if h.hexdigest().lower() == ARM_GCC_SHA256:
                need_download = False
            else:
                _toolchain_file_op('删除无效工具链缓存', zip_path)

        if need_download:
            print('  首次刷写需要下载官方 Arm GNU Toolchain 14.3.Rel1（约 250 MB，下载后永久缓存）…', flush=True)
            _download_toolchain(zip_path)

        print('  SHA-256 校验通过，正在解压 Arm GNU 工具链…', flush=True)
        extract_dir = Path(tempfile.mkdtemp(dir=tmp_parent, prefix='gcc_extract_'))
        old_backup = tmp_parent / f'toolchain_old_{extract_dir.name}'
        try:
            with zipfile.ZipFile(zip_path, 'r') as zf:
                _safe_extract_zip(zf, extract_dir)
            if _toolchain_ready(extract_dir):
                stage_root = extract_dir
            else:
                nested = [p for p in extract_dir.iterdir() if p.is_dir() and _toolchain_ready(p)]
                if not nested:
                    raise RuntimeError('解压 Arm 工具链后未找到完整的 bin/arm-none-eabi-{gcc,nm,objcopy}.exe')
                stage_root = nested[0]
            had_old = tc_dir.exists()
            if had_old:
                _toolchain_file_op('备份原工具链目录', tc_dir, old_backup)
            try:
                _toolchain_file_op('安装新工具链目录', stage_root, tc_dir)
                gcc = make_patch.compiler()
            except BaseException as install_error:
                if had_old:
                    try:
                        if tc_dir.exists():
                            raise RuntimeError(f'回滚目标已存在：{tc_dir}')
                        # Finish restoring the original directory even if cancellation is pending.
                        _toolchain_file_op('恢复原工具链目录', old_backup, tc_dir, cancellable=False)
                    except Exception as rollback_error:
                        raise RuntimeError(
                            f'{install_error}\n{rollback_error}\n原工具链备份保留在：{old_backup}'
                        ) from rollback_error
                raise
            if had_old:
                shutil.rmtree(old_backup, ignore_errors=True)
            return gcc
        finally:
            shutil.rmtree(extract_dir, ignore_errors=True)
    finally:
        _release_win_mutex(mutex)


def discover_backups(default_dir: Path) -> list[dict]:
    """Scan `default_dir` and any isolated sibling `default_dir_*` folders for stock firmware backups."""
    candidates: list[Path] = []
    if default_dir.is_dir():
        candidates.append(default_dir)
    if default_dir.parent.is_dir():
        prefix = f'{default_dir.name}_'
        for child in sorted(default_dir.parent.iterdir(), reverse=True):
            if child.is_dir() and child.name.startswith(prefix) and not child.name.endswith('_runs'):
                candidates.append(child)
    results: list[dict] = []
    for d in candidates:
        if not any((d / f).exists() for f, _ in BACKUP_FILES):
            continue
        meta_path = d / 'backup_meta.json'
        saved_at = None
        if meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text(encoding='utf-8'))
                if isinstance(meta, dict) and isinstance(meta.get('saved_at'), str):
                    saved_at = meta['saved_at']
            except Exception:  # noqa: BLE001
                pass
        try:
            target, _boot, padded, _cfg, build_str = verify_backup_dir_any(d, allow_custom_stock=True)
            results.append({
                'path': str(d),
                'name': d.name,
                'target': target.name if target is not None else 'custom_stock',
                'build_string': build_str,
                'app_sha256': digest(padded),
                'saved_at': saved_at,
                'valid': True,
                'error': None,
            })
        except Exception as exc:  # noqa: BLE001
            results.append({
                'path': str(d),
                'name': d.name,
                'target': None,
                'build_string': None,
                'app_sha256': None,
                'saved_at': saved_at,
                'valid': False,
                'error': str(exc),
            })
    return results


def run_probe_json(backup_dir: Path) -> int:
    """Fast, non-destructive read-only status probe for the desktop UI."""
    tc_dir = make_patch.toolchain_dir()
    prebuilt_ready = make_patch.prebuilt_ready()
    dfu_present = False
    dfu_problem = None
    dfu_error = None
    if sys.platform in ('win32', 'darwin'):
        try:
            _, dev, dfu_problem = probe_dfu()
            dfu_present = dev is not None or dfu_problem is not None
        except Exception as exc:  # noqa: BLE001
            dfu_error = str(exc)
    try:
        make_patch.compiler()
        compiler_ready = True
    except ValueError:
        compiler_ready = False
    payload = {
        'platform': sys.platform,
        'supported': sys.platform in ('win32', 'darwin'),
        'driver_mode': 'winusb' if sys.platform == 'win32' else 'native',
        'supports_backup_free_restore': True,
        'supports_baseline_restore': True,
        'baseline_targets': [
            dict(name=t.name, build_string=t.build_string, stock_shas=list(t.stock_shas))
            for t in make_patch.TARGETS if t.name in BASELINE_TARGETS
        ],
        'supports_cloud_fallback': True,
        'latest_patch_version': LATEST_PATCH_VERSION,
        'release_catalog': [
            dict(version=v, flags=profile.flags, flags2=profile.flags2,
                 builds=[t.build_string for t in make_patch.release_targets(v)])
            for v, profile in DISPLAY_RELEASES.items()
        ],
        'latest_flags': LATEST_FLAGS,
        'latest_flags2': LATEST_FLAGS2,
        'prebuilt_ready': prebuilt_ready,
        'patch_engine': 'prebuilt' if prebuilt_ready else 'toolchain',
        'toolchain_dir': str(tc_dir),
        'toolchain_ready': compiler_ready,
        'default_backup_dir': str(backup_dir),
        'backups': discover_backups(backup_dir),
        'dfu_present': dfu_present,
        'dfu_problem': dfu_problem,
        'dfu_error': dfu_error,
        'screen_driver_mismatch': screen_driver_mismatch(),
        'aula_hub_running': _aula_hub_running(),
        'upgrade_target': (
            {'name': up.name, 'label': up.label or up.name, 'build_string': up.build_string}
            if (up := active_upgrade_target()) is not None else None
        ),
        'supported_targets': [
            {
                'name': t.name,
                'label': t.label or t.name,
                'build_string': t.build_string,
                'sha256': t.sha256,
                'approved_release_sha256': t.approved_release_sha256,
                'cdn_ready': bool(t.cdn_url),
                'ui_pack': t.ui_pack,
                'ui_cdn_ready': bool((ui := t.paired_ui_pack()) is not None and ui.cdn_url),
                'hw_verified': all(sha in HARDWARE_VERIFIED_RELEASES for sha in t.approved_release_shas),
            }
            for t in make_patch.TARGETS
        ],
    }
    print(json.dumps(payload, ensure_ascii=False), flush=True)
    return 0


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def bootloader_stable_sha256(boot: bytes) -> str:
    """SHA-256 of the 32 KiB bootloader excluding the 16-byte trial flag row (0x7F00..0x7F0F)."""
    dfu_flash.require(len(boot) == dfu_flash.BASE, f'无效的 Bootloader 长度：{len(boot)}')
    return digest(boot[:dfu_flash.TRIAL_ROW_OFF] + boot[dfu_flash.TRIAL_ROW_OFF + dfu_flash.TRIAL_ROW_LEN:])


def verify_bootloader_sanity(boot: bytes, target: make_patch.Target, *, allow_unknown: bool = False) -> str:
    """Check bootloader vectors, trial row, and known stable fingerprint for `target`."""
    dfu_flash.require(len(boot) == dfu_flash.BASE, f'无效的 Bootloader 长度：{len(boot)}')
    sp, reset = struct.unpack_from('<II', boot)
    dfu_flash.require(sp >> 24 == 0x20 and (reset & 1) and 0 <= (reset & ~1) < dfu_flash.TRIAL_ROW_OFF,
                      'Bootloader 向量表异常，已安全中止。')
    row = boot[dfu_flash.TRIAL_ROW_OFF:dfu_flash.TRIAL_ROW_OFF + dfu_flash.TRIAL_ROW_LEN]
    dfu_flash.require(row in (dfu_flash.TRIAL_ROW_CLEARED, dfu_flash.TRIAL_ROW_ACTIVE),
                      f'Bootloader 试运行标志行处于未知状态：{row.hex()}')
    stable_sha = bootloader_stable_sha256(boot)
    if not allow_unknown and stable_sha not in target.known_bootloader_stable_shas:
        raise ValueError(
            f'设备 Bootloader 稳定指纹（{stable_sha[:16]}…）不在 {target.name} 的已验证列表中。\n'
            '为防止未知硬件批次不兼容，已安全中止（本次只读快照已保存）。\n'
            '如确为开发者已核验的新批次，可显式附加 `--allow-unknown-bootloader`。'
        )
    return stable_sha


def verify_bootloader_matches_backup(device_bootloader: bytes, backup_dir: Path) -> bytes:
    """Verify `device_bootloader` matches `backup_dir/bootloader_0000_8000.bin` outside 0x7F00..0x7F0F."""
    saved_bl = backup_dir / 'bootloader_0000_8000.bin'
    if not saved_bl.is_file():
        raise ValueError(f'备份目录 {backup_dir} 缺少 bootloader_0000_8000.bin，无法核验是否属于同一台设备，已拒绝继续。')
    ref_boot = saved_bl.read_bytes()
    try:
        dfu_flash.verify_bootloader_compatible(device_bootloader, ref_boot)
    except ValueError as exc:
        raise ValueError(
            f'设备当前 Bootloader（稳定指纹 {bootloader_stable_sha256(device_bootloader)[:16]}）与备份目录 {backup_dir} 不一致（{exc}），'
            '说明这份备份可能来自另一批/另一台设备，已拒绝使用该备份。'
        ) from exc
    return ref_boot


_BUILD_BANNER_RE = re.compile(rb'V\d+\.\d+\.\d+ [A-Z][a-z]{2} [ \d]\d 20\d\d \d\d:\d\d:\d\d')
_BUILD_PARTS_RE = re.compile(
    r'^V(\d+)\.(\d+)\.(\d+)\s+([A-Z][a-z]{2})\s+(\d{1,2})\s+(20\d\d)\s+(\d\d):(\d\d):(\d\d)$'
)
_MONTHS = {
    'Jan': 1, 'Feb': 2, 'Mar': 3, 'Apr': 4, 'May': 5, 'Jun': 6,
    'Jul': 7, 'Aug': 8, 'Sep': 9, 'Oct': 10, 'Nov': 11, 'Dec': 12,
}
_RUNTIME_MAGIC = struct.pack('<I', 0x3154534E)  # b'NST1' embedded in rt_init/rt_ba/rt_gui literal pool
_DFU_SUFFIX_PREFIX = bytes.fromhex('ffff00104255000155464410')  # USB DFU 1.1 suffix for VID 5542 PID 1000 ("UFD", len 16)


def parse_build_string(build_str: str) -> tuple[tuple[int, int, int], datetime] | None:
    """Parse an AULA build banner like `V1.0.3 Sep  6 2026 20:47:09` into `(version_tuple, datetime)`."""
    m = _BUILD_PARTS_RE.match(build_str.strip())
    if not m:
        return None
    month = _MONTHS.get(m.group(4))
    if month is None:
        return None
    try:
        ver = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
        dt = datetime(int(m.group(6)), month, int(m.group(5)),
                      int(m.group(7)), int(m.group(8)), int(m.group(9)))
        return ver, dt
    except ValueError:
        return None


def is_newer_than_baseline(device_build: str, baseline_build: str) -> bool:
    """Return True if `device_build` is newer than `baseline_build` (or unparseable — fail closed).

    Same version on the same calendar day (e.g. factory 23:18 vs cloud 20:47) is treated as
    same-generation (False); any higher version or later calendar date is treated as newer (True).
    """
    dev = parse_build_string(device_build)
    base = parse_build_string(baseline_build)
    if dev is None or base is None:
        return True
    dev_ver, dev_dt = dev
    base_ver, base_dt = base
    if dev_ver != base_ver:
        return dev_ver > base_ver
    return dev_dt.date() > base_dt.date()


def _custom_stock_registry_path() -> Path:
    return dfu_ops.data_dir() / 'custom_stock_registry.json'


def _is_sha256_hex(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(c in '0123456789abcdef' for c in value)


def _load_custom_stock_registry(*, strict: bool = True) -> list[dict]:
    """Load the independent trusted `custom_stock` registry; fail closed on corruption so history is never overwritten."""
    path = _custom_stock_registry_path()
    if not path.is_file():
        return []
    try:
        doc = json.loads(path.read_text(encoding='utf-8'))
    except Exception as exc:  # noqa: BLE001
        if strict:
            raise ValueError(
                f'自定义原厂备份可信登记簿 {path} 损坏或无法读取（{exc}）。\n'
                '为防止历史恢复凭据丢失或被篡改，已安全中止操作并保留原文件。'
            ) from exc
        return []
    valid_schema = (
        isinstance(doc, dict)
        and doc.get('format') == 1
        and isinstance(doc.get('entries'), list)
        and all(
            isinstance(e, dict)
            and isinstance(e.get('backup_dir'), str) and bool(e['backup_dir'])
            and _is_sha256_hex(e.get('app_sha256'))
            and _is_sha256_hex(e.get('bootloader_stable_sha256'))
            and _is_sha256_hex(e.get('config_sha256'))
            and isinstance(e.get('device_serial'), str)
            and isinstance(e.get('build_string'), str)
            for e in doc['entries']
        )
    )
    if not valid_schema:
        if strict:
            raise ValueError(f'自定义原厂备份可信登记簿 {path} 结构或摘要字段无效，已安全中止操作并保留原文件。')
        return []
    return list(doc['entries'])


def _record_custom_stock_registry(backup_dir: Path, bootloader: bytes, app: bytes, config: bytes,
                                  build_string: str, device_serial: str | None) -> None:
    """Persist an independent trusted digest of an archived `custom_stock` backup outside `backup_dir`."""
    path = _custom_stock_registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    entries = _load_custom_stock_registry(strict=True)
    rec = {
        'backup_dir': str(backup_dir.resolve()),
        'app_sha256': digest(app),
        'bootloader_stable_sha256': bootloader_stable_sha256(bootloader),
        'config_sha256': digest(config),
        'device_serial': device_serial or '',
        'build_string': build_string,
        'saved_at': datetime.now().astimezone().isoformat(timespec='seconds'),
    }
    entries = [e for e in entries if not (e.get('backup_dir') == rec['backup_dir'] and e.get('app_sha256') == rec['app_sha256'])]
    entries.append(rec)
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps({'format': 1, 'entries': entries}, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    os.replace(tmp, path)


def _check_registered_path_not_replaced(backup_dir: Path, app_sha: str) -> None:
    """Reject if `backup_dir` was registered as a `custom_stock` directory and its App binary was later swapped."""
    resolved = str(backup_dir.resolve())
    entries = _load_custom_stock_registry(strict=True)
    path_entries = [e for e in entries if e.get('backup_dir') == resolved]
    if path_entries and not any(e.get('app_sha256') == app_sha for e in path_entries):
        raise ValueError(
            f'自定义原厂备份目录 {backup_dir} 中的镜像摘要与首次可信登记记录不一致，疑似目录内容被替换，已拒绝使用。'
        )


def _verify_custom_stock_against_registry(backup_dir: Path, app_sha: str, boot_stable_sha: str,
                                          *, config_sha: str | None = None,
                                          expected_serial: str | None = None) -> None:
    """Reject a `custom_stock` backup whose digests/serial do not match the independent local registry."""
    _check_registered_path_not_replaced(backup_dir, app_sha)
    entries = _load_custom_stock_registry(strict=True)
    if not entries:
        raise ValueError(
            f'自定义原厂备份 {backup_dir} 未在本机独立可信登记簿（{_custom_stock_registry_path()}）中记录，'
            '为防止备份目录被整体篡改，已拒绝自动使用。'
        )
    matched = [
        e for e in entries
        if e['app_sha256'] == app_sha
        and e['bootloader_stable_sha256'] == boot_stable_sha
        and (config_sha is None or e['config_sha256'] == config_sha)
        and (expected_serial is None or e['device_serial'] == expected_serial)
    ]
    if not matched:
        raise ValueError(
            f'自定义原厂备份 {backup_dir}（SHA-256: {app_sha[:16]}…）与独立可信登记簿中的设备/摘要绑定不匹配，'
            '疑似备份被篡改或来自其他设备，已拒绝使用。'
        )


def extract_build_string(app: bytes) -> str:
    """Extract the AULA screen firmware build string (e.g. `V1.0.3 Sep  6 2026 ...`) when present."""
    matches = _BUILD_BANNER_RE.findall(app)
    if matches:
        return matches[-1].decode('ascii', errors='replace')
    return '未知原厂版本'


def verify_dfu_suffix_crc(app: bytes) -> int:
    """Verify the standard USB DFU 1.1 16-byte suffix (VID 5542 / PID 1000 + inverted CRC-32) of an AULA stock image.

    Returns the exact byte end offset of the stock image (including the 16-byte suffix).
    Even a single 1-bit corruption anywhere in the stock code fails this check deterministically.
    """
    non_ff = len(app.rstrip(b'\xff'))
    dfu_flash.require(non_ff >= 0x1000, '设备 App 区有效内容过短，不像是完整原厂固件。')
    # Search backward near `non_ff` (tolerating trailing 0xFF bytes inside the 4-byte CRC itself).
    search_start = max(0, non_ff - 20)
    magic_pos = app.rfind(_DFU_SUFFIX_PREFIX, search_start, min(len(app), non_ff + 1))
    dfu_flash.require(
        magic_pos >= 0x1000 and magic_pos + 16 <= len(app),
        '设备 App 区缺少有效的 AULA USB DFU 1.1 校验尾（VID 5542 / PID 1000），疑似损坏或非标准原厂固件，已安全中止。',
    )
    end = magic_pos + 16
    dfu_flash.require(
        app[end:] == b'\xff' * (len(app) - end),
        '设备 App 区 DFU 校验尾之后存在额外数据（疑似已打补丁或尾部损坏），已安全中止。',
    )
    stored_crc = struct.unpack_from('<I', app, magic_pos + 12)[0]
    computed_crc = (~zlib.crc32(app[:magic_pos + 12])) & 0xFFFFFFFF
    dfu_flash.require(
        stored_crc == computed_crc,
        f'设备 App 区原厂 DFU CRC-32 校验失败（存储 0x{stored_crc:08X} != 计算 0x{computed_crc:08X}），'
        '说明原厂固件镜像已损坏，拒绝当作原厂备份或覆盖写入。',
    )
    return end


def verify_custom_stock_app(app: bytes) -> str:
    """Verify an unrecognized App flash snapshot is an intact, unpatched AULA Neos75 stock firmware."""
    dfu_flash.require(len(app) == make_patch.APP_SIZE, f'设备 App 快照长度异常：{len(app)}')
    sp, reset = struct.unpack_from('<II', app, 0)
    dfu_flash.require(
        0x20000000 <= sp <= 0x20010000 and (sp & 3) == 0
        and (reset & 1) == 1 and make_patch.BASE <= (reset & ~1) < dfu_flash.LIMIT,
        '设备 App 区向量表异常（不像是有效的 Neos75 屏幕原厂固件），已安全中止写入。',
    )
    dfu_flash.require(any(b != 0xFF for b in app[:0x1000]), '设备 App 区为空（全 0xFF），已安全中止写入。')
    code_off = min(t.code_addr for t in make_patch.TARGETS) - make_patch.BASE
    dfu_flash.require(
        _RUNTIME_MAGIC not in app[code_off:],
        '设备闪存尾部包含实时补丁运行库特征，但未能匹配已登记官方补丁（可能已损坏或为未登记自编译版本），拒绝当作原厂固件备份。',
    )
    dfu_flash.require(
        b'ZG06_2.31_V2.0' in app and bool(_BUILD_BANNER_RE.search(app)),
        '设备 App 区未包含完整的 Neos75（ZG06_2.31_V2.0）原厂构建标识，已安全中止写入。',
    )
    verify_dfu_suffix_crc(app)
    return extract_build_string(app)


def verify_backup_dir_any(backup_dir: Path, *,
                          expected_bootloader: bytes | None = None,
                          expected_app_sha: str | None = None,
                          expected_config_sha: str | None = None,
                          expected_serial: str | None = None,
                          require_manifest: bool = False,
                          allow_custom_stock: bool = False,
                          check_registry: bool = True) -> tuple[make_patch.Target | None, bytes, bytes, bytes, str]:
    """Validate a complete backup directory, optionally accepting a verified `custom_stock` backup."""
    loaded: dict[str, bytes] = {}
    for fname, expected_len in BACKUP_FILES:
        p = backup_dir / fname
        if not p.is_file():
            raise ValueError(f'备份目录 {backup_dir} 缺少必要文件：{fname}')
        data = p.read_bytes()
        if len(data) != expected_len:
            raise ValueError(f'备份文件 {p} 长度异常：{len(data)} != {expected_len}')
        loaded[fname] = data

    verified_manifest_files: set[str] = set()
    meta_doc: dict | None = None
    for manifest_name in ('sha256.json', 'backup_meta.json'):
        mp = backup_dir / manifest_name
        check_serial = manifest_name == 'backup_meta.json' and expected_serial is not None
        if not mp.is_file():
            if check_serial and require_manifest:
                raise ValueError(f'备份目录 {backup_dir} 缺少 backup_meta.json，无法核对设备序列号')
            continue
        try:
            doc = json.loads(mp.read_text(encoding='utf-8'))
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f'备份校验清单 {mp} 损坏：{exc}') from exc
        if not isinstance(doc, dict):
            raise ValueError(f'备份校验清单 {mp} 格式无效（期望 JSON 对象）')
        if manifest_name == 'backup_meta.json':
            meta_doc = doc
        hashes = doc.get('sha256') if manifest_name == 'backup_meta.json' else doc
        if not isinstance(hashes, dict):
            raise ValueError(f'备份校验清单 {mp} 缺少有效的 sha256 映射')
        for fname, _ in BACKUP_FILES:
            expected = hashes.get(fname)
            if not isinstance(expected, str) or len(expected) != 64:
                raise ValueError(f'备份校验清单 {mp} 缺少 {fname} 的完整 SHA-256')
            if digest(loaded[fname]) != expected.lower():
                raise ValueError(f'备份文件 {backup_dir / fname} 校验和不匹配清单 {manifest_name}')
            verified_manifest_files.add(fname)
        if check_serial:
            meta_serial = doc.get('device_serial')
            if not isinstance(meta_serial, str) or not meta_serial:
                raise ValueError(f'备份元数据 {mp} 缺少有效的设备序列号 device_serial')
            if meta_serial != expected_serial:
                raise ValueError(f'备份元数据设备序列号（{meta_serial}）与当前设备（{expected_serial}）不一致')

    if require_manifest and verified_manifest_files != {f for f, _ in BACKUP_FILES}:
        raise ValueError(f'备份目录 {backup_dir} 缺少完整的 sha256.json / backup_meta.json 校验清单')

    boot = loaded['bootloader_0000_8000.bin']
    app = loaded['app_8000_7F000.bin']
    cfg = loaded['config_7F000_80000.bin']
    if check_registry:
        # Check BEFORE target classification so replacing a registered `custom_stock` directory
        # with an official image is still caught as directory tampering!
        _check_registered_path_not_replaced(backup_dir, digest(app))
    target: make_patch.Target | None
    try:
        target, padded = make_patch.check_input(app)
        build_str = target.build_string
    except ValueError:
        if not (allow_custom_stock and isinstance(meta_doc, dict)
                and meta_doc.get('custom_stock') is True
                and meta_doc.get('target') == 'custom_stock'
                and verified_manifest_files == {f for f, _ in BACKUP_FILES}):
            raise
        target = None
        padded = app
        build_str = str(meta_doc.get('build_string') or verify_custom_stock_app(app))
        verify_custom_stock_app(app)
        if check_registry:
            _verify_custom_stock_against_registry(
                backup_dir, digest(padded), bootloader_stable_sha256(boot),
                config_sha=digest(cfg), expected_serial=expected_serial,
            )
    if expected_app_sha is not None and digest(padded) != expected_app_sha:
        raise ValueError(f'备份目录 {backup_dir} 中的原厂 App 摘要与当前设备不一致')
    if expected_config_sha is not None and digest(cfg) != expected_config_sha:
        raise ValueError(f'备份目录 {backup_dir} 中的 Config 区摘要与当前设备不一致')
    if expected_bootloader is not None:
        dfu_flash.verify_bootloader_compatible(expected_bootloader, boot)
    else:
        dfu_flash.verify_bootloader_compatible(boot, boot)
    return target, boot, padded, cfg, build_str


def verify_backup_dir(backup_dir: Path, *,
                      expected_bootloader: bytes | None = None,
                      expected_app_sha: str | None = None,
                      expected_config_sha: str | None = None,
                      expected_serial: str | None = None,
                      require_manifest: bool = False) -> tuple[make_patch.Target, bytes, bytes, bytes]:
    """Re-read and strictly validate a complete supported-stock backup directory from disk."""
    target, boot, padded, cfg, _ = verify_backup_dir_any(
        backup_dir,
        expected_bootloader=expected_bootloader,
        expected_app_sha=expected_app_sha,
        expected_config_sha=expected_config_sha,
        expected_serial=expected_serial,
        require_manifest=require_manifest,
        allow_custom_stock=False,
    )
    assert target is not None
    return target, boot, padded, cfg


def _atomic_write_backup_dir(dest_dir: Path, bootloader: bytes, app: bytes, config: bytes,
                             target: make_patch.Target | None, device_serial: str | None = None,
                             *, build_string: str | None = None) -> None:
    """Atomically stage, verify from disk, and publish a full stock backup as a single directory rename."""
    dest_dir.parent.mkdir(parents=True, exist_ok=True)
    if dest_dir.exists():
        raise FileExistsError(f'目标备份目录 {dest_dir} 已存在，拒绝非原子覆写。')
    is_custom = target is None
    stage = Path(tempfile.mkdtemp(dir=dest_dir.parent, prefix=f'.{dest_dir.name}.staging_'))
    try:
        files = {
            'bootloader_0000_8000.bin': bootloader,
            'app_8000_7F000.bin': app,
            'config_7F000_80000.bin': config,
        }
        hashes = {}
        for fname, blob in files.items():
            (stage / fname).write_bytes(blob)
            hashes[fname] = digest(blob)
        (stage / 'sha256.json').write_text(json.dumps(hashes, indent=2) + '\n', encoding='utf-8')
        meta = {
            'target': target.name if target is not None else 'custom_stock',
            'custom_stock': is_custom,
            'build_string': target.build_string if target is not None else (build_string or extract_build_string(app)),
            'bootloader_stable_sha256': bootloader_stable_sha256(bootloader),
            'device_serial': device_serial or '',
            'saved_at': datetime.now().astimezone().isoformat(timespec='seconds'),
            'sha256': hashes,
        }
        (stage / 'backup_meta.json').write_text(json.dumps(meta, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        # Re-read and verify the staged backup from disk BEFORE atomic directory publish.
        verify_backup_dir_any(
            stage,
            expected_bootloader=bootloader,
            expected_app_sha=digest(app),
            expected_config_sha=digest(config),
            expected_serial=device_serial,
            require_manifest=True,
            allow_custom_stock=is_custom,
            check_registry=False,
        )
        os.replace(stage, dest_dir)
        if is_custom:
            _record_custom_stock_registry(dest_dir, bootloader, app, config, meta['build_string'], device_serial)
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise


def ensure_verified_backup(backup_dir: Path, bootloader: bytes, app: bytes, config: bytes,
                           target: make_patch.Target | None, device_serial: str | None = None,
                           *, build_string: str | None = None) -> tuple[Path, bool]:
    """Ensure a complete, verified permanent stock backup exists on disk for THIS device & build.

    - If `backup_dir` does not exist yet, publishes atomically there as a single directory rename.
    - If `backup_dir` already exists AND passes strict manifest + bootloader + app + config + serial
      verification, keeps it untouched and returns `(backup_dir, False)`.
    - Otherwise (missing manifest, corrupted/incomplete files, different config/device/build, or
      pre-existing non-empty directory), NEVER overwrites `backup_dir`: creates an isolated sibling
      directory atomically and returns `(isolated_dir, True)`.
    """
    is_custom = target is None
    tag_name = target.name if target is not None else 'custom_stock'
    if not backup_dir.exists():
        _atomic_write_backup_dir(backup_dir, bootloader, app, config, target,
                                 device_serial=device_serial, build_string=build_string)
        verify_backup_dir_any(
            backup_dir,
            expected_bootloader=bootloader,
            expected_app_sha=digest(app),
            expected_config_sha=digest(config),
            expected_serial=device_serial,
            require_manifest=True,
            allow_custom_stock=is_custom,
        )
        return backup_dir, True

    try:
        verify_backup_dir_any(
            backup_dir,
            expected_bootloader=bootloader,
            expected_app_sha=digest(app),
            expected_config_sha=digest(config),
            expected_serial=device_serial,
            require_manifest=True,
            allow_custom_stock=is_custom,
        )
        return backup_dir, False
    except ValueError:
        boot_tag = bootloader_stable_sha256(bootloader)[:8]
        ts = datetime.now().strftime('%Y%m%d_%H%M%S')
        isolated = backup_dir.parent / f'{backup_dir.name}_{tag_name}_{boot_tag}_{ts}'
        suffix = 1
        while isolated.exists():
            suffix += 1
            isolated = backup_dir.parent / f'{backup_dir.name}_{tag_name}_{boot_tag}_{ts}_{suffix}'
        _atomic_write_backup_dir(isolated, bootloader, app, config, target,
                                 device_serial=device_serial, build_string=build_string)
        verify_backup_dir_any(
            isolated,
            expected_bootloader=bootloader,
            expected_app_sha=digest(app),
            expected_config_sha=digest(config),
            expected_serial=device_serial,
            require_manifest=True,
            allow_custom_stock=is_custom,
        )
        return isolated, True


@dataclass(frozen=True)
class RestorePlanInfo:
    target: make_patch.Target | None
    ref_boot: bytes
    stock_app: bytes
    source_kind: str
    source_label: str
    backup_dir: Path | None
    device_state: str
    backup_saved_new: bool
    build_string: str = ''
    device_build_string: str = ''


def resolve_restore_source(device_app: bytes, bootloader: bytes, backup_dir: Path, *,
                           source_mode: str, default_backup_dir: Path, dev_serial: str | None,
                           allow_unknown_bootloader: bool, config: bytes) -> RestorePlanInfo:
    """Select a device-compatible backup (supported or verified custom_stock) or reconstruct from flash."""
    dfu_flash.require(source_mode in ('auto', 'backup', 'unpatch'), '无效的恢复来源')
    dfu_flash.require(len(device_app) == make_patch.APP_SIZE, '设备 App 快照长度异常')
    try:
        cur_target, reconstructed, state = make_patch.unpatch_to_stock(device_app)
    except ValueError:
        cur_target = _identify_device_app_target(device_app)
        reconstructed = None
        state = 'patched' if cur_target else 'unknown'

    cur_custom_build: str | None = None
    if cur_target is None:
        try:
            cur_custom_build = verify_custom_stock_app(device_app)
            state = 'custom_stock'
        except ValueError:
            cur_custom_build = None

    cur_build_string = (
        cur_target.build_string if cur_target is not None
        else (cur_custom_build or extract_build_string(device_app))
    )

    def local_backup(directory: Path, *, allow_custom_stock: bool) -> RestorePlanInfo:
        target, ref_boot, stock, _bak_cfg, build_str = verify_backup_dir_any(
            directory, expected_bootloader=bootloader, expected_serial=dev_serial,
            allow_custom_stock=allow_custom_stock)
        # Never overwrite an already-intact unpatched custom stock firmware (e.g. a newer official build
        # not yet in TARGETS) with a backup of a different version — App-only downgrade mismatches
        # external SPI flash UI resources / keyboard MCU.
        if state == 'custom_stock':
            if digest(stock) != digest(device_app):
                raise ValueError(
                    f'设备当前已运行完整未修改的原厂固件（{cur_custom_build}），'
                    f'而备份 {directory} 为不同版本（{build_str}）。\n'
                    '屏幕 DFU 仅覆盖片内 App，已拒绝跨版本覆盖，避免与外部 UI 资源包或键盘主控版本错配。'
                )
            ref_target = target or make_patch.target_by_name(OFFICIAL_CLOUD_STOCK_TARGET)
            verify_bootloader_sanity(bootloader, ref_target, allow_unknown=allow_unknown_bootloader)
            label = '已校验的本机原厂备份' if target is not None else '已校验的本机原厂备份（自定义原厂版本）'
            return RestorePlanInfo(target, ref_boot, stock, 'local_backup', label,
                                   directory, state, False, build_str, cur_build_string)

        if target is not None:
            if cur_target is not None and cur_target != target:
                raise ValueError(f'设备为 {cur_target.name}（{cur_target.build_string}），'
                                 f'备份 {directory} 为 {target.name}（{target.build_string}）。'
                                 '已拒绝跨构建恢复，请选择与设备匹配的原厂备份。')
            # Even when flash is corrupted/unknown, refuse an official backup whose build string contradicts
            # a readable build banner still present in flash.
            if cur_target is None and cur_build_string != '未知原厂版本' and cur_build_string != target.build_string:
                raise ValueError(
                    f'设备闪存内构建标识为 {cur_build_string}，'
                    f'而备份 {directory} 为 {target.name}（{target.build_string}）。\n'
                    '已拒绝跨版本恢复，避免片内 App 与外部 UI 资源包或键盘主控版本错配。'
                )
            verify_bootloader_sanity(bootloader, target, allow_unknown=allow_unknown_bootloader)
            return RestorePlanInfo(target, ref_boot, stock, 'local_backup', '已校验的本机原厂备份',
                                   directory, state, False, target.build_string, cur_build_string)

        # Backup is a verified `custom_stock` backup (target is None):
        # Refuse overwriting a device that is already running a known official stock build.
        if state in ('stock', 'stock_with_tail') and cur_target is not None:
            raise ValueError(
                f'设备当前已是官方原厂固件 {cur_target.name}（{cur_target.build_string}），'
                f'而备份 {directory} 为自定义原厂版本（{build_str}）。'
                '已拒绝跨构建恢复，请选择与设备匹配的原厂备份。'
            )
        ref_target = make_patch.target_by_name(OFFICIAL_CLOUD_STOCK_TARGET)
        verify_bootloader_sanity(bootloader, ref_target, allow_unknown=allow_unknown_bootloader)
        return RestorePlanInfo(None, ref_boot, stock, 'local_backup', '已校验的本机原厂备份（自定义原厂版本）',
                               directory, state, False, build_str, cur_build_string)

    if source_mode == 'backup':
        try:
            return local_backup(backup_dir, allow_custom_stock=True)
        except (OSError, ValueError) as exc:
            raise ValueError(f'无法使用所选原厂备份 {backup_dir}：{exc}') from exc

    if source_mode == 'auto':
        if state == 'custom_stock':
            if backup_dir != default_backup_dir:
                try:
                    return local_backup(backup_dir, allow_custom_stock=True)
                except (OSError, ValueError) as exc:
                    raise ValueError(f'无法使用所选原厂备份 {backup_dir}：{exc}') from exc
            return RestorePlanInfo(
                None, bootloader, device_app, 'device_stock',
                f'设备当前已是完整原厂固件（{cur_custom_build}）',
                None, 'custom_stock', False, cur_custom_build or '', cur_build_string,
            )
        if state == 'unknown':
            banner_note = f'（检测到构建标识：{cur_build_string}）' if cur_build_string != '未知原厂版本' else ''
            raise ValueError(
                f'无法识别设备当前固件版本{banner_note}，为防止自动模式误选旧版备份造成跨版本错配，已安全中止。\n'
                '请核对版本后使用 `--restore-source backup --backup <目录>`（或在界面下拉框中手动选择对应的「本机备份」）恢复原厂备份。'
            )
        if backup_dir != default_backup_dir:
            try:
                chosen = local_backup(backup_dir, allow_custom_stock=True)
            except (OSError, ValueError) as exc:
                raise ValueError(f'无法使用所选原厂备份 {backup_dir}：{exc}') from exc
            if chosen.target is not None:
                return chosen
            raise ValueError(
                f'目录 {backup_dir} 为自定义原厂备份（{chosen.build_string}），'
                '但 DFU 模式下的通用序列号无法在自动模式中唯一确认其归属当前物理键盘。\n'
                f'如确认还原该自定义原厂固件，请显式执行 `--restore --restore-source backup --backup "{backup_dir}"`；'
                f'仅当确认设备原本即为 {cur_build_string} 时，才可执行 `--restore --restore-source unpatch` 还原官方基线。'
            )
        # Auto mode on the default backup directory: collect ALL compatible candidates (default + siblings)
        # BEFORE choosing, so a default-dir backup from Keyboard A never silently overrides Keyboard B.
        # Because DFU bootloaders share generic serials (e.g. 'UB32') and fresh keyboards may share
        # identical Config sectors, auto mode NEVER silently picks a `custom_stock` backup when the
        # connected device could have been flashed via Option C (cur_target is None or cloud baseline).
        candidate_dirs: list[Path] = []
        seen_resolved: set[str] = set()
        for d in [backup_dir, *(Path(e['path']) for e in discover_backups(default_backup_dir) if e['valid'])]:
            key = str(d.resolve())
            if key not in seen_resolved:
                seen_resolved.add(key)
                candidate_dirs.append(d)
        official_matches: list[RestorePlanInfo] = []
        custom_matches: list[RestorePlanInfo] = []
        for directory in candidate_dirs:
            try:
                info = local_backup(directory, allow_custom_stock=True)
            except (OSError, ValueError):
                continue
            if info.target is None:
                custom_matches.append(info)
            else:
                official_matches.append(info)
        if custom_matches:
            paths = '\n'.join(f'  - {m.backup_dir} ({m.build_string}, {digest(m.stock_app)[:12]}…)' for m in custom_matches)
            raise ValueError(
                f'发现自定义原厂备份，但 DFU 模式下的通用序列号无法在自动模式中唯一确认其归属当前物理键盘：\n{paths}\n'
                '为防止跨键盘误刷，自动模式不会静默选择自定义原厂备份。\n'
                '请使用 `--restore-source backup --backup <目录>`（或在界面下拉框中直接选择对应「本机备份」）明确还原自定义原厂固件；\n'
                f'仅当确认设备原本就是 {cur_build_string} 时，才使用 `--restore-source unpatch` 还原当前官方基线。'
            )
        if official_matches:
            distinct_shas = {digest(m.stock_app) for m in official_matches}
            if len(distinct_shas) == 1:
                return official_matches[0]
            paths = '\n'.join(f'  - {m.backup_dir} ({m.build_string}, {digest(m.stock_app)[:12]}…)' for m in official_matches)
            raise ValueError(
                f'发现多个不同的原厂备份均匹配当前 Bootloader/序列号，无法安全自动选择：\n{paths}\n'
                '请使用 `--restore-source backup --backup <目录>`（或在界面下拉框中）明确指定对应这把键盘的原厂备份。'
            )

    if state == 'custom_stock':
        return RestorePlanInfo(
            None, bootloader, device_app, 'device_stock',
            f'设备当前已是完整原厂固件（{cur_custom_build}）',
            None, 'custom_stock', False, cur_custom_build or '', cur_build_string,
        )
    if reconstructed is None or cur_target is None:
        raise ValueError('无法从设备快照还原已知原厂 SHA-256。请用 --restore-source backup --backup '
                         '指定这台设备的有效原厂备份，再尝试恢复。')
    verify_bootloader_sanity(bootloader, cur_target, allow_unknown=allow_unknown_bootloader)
    dfu_flash.require(digest(reconstructed) in cur_target.stock_shas, '重建的原厂 App 摘要不匹配')
    directory, created = ensure_verified_backup(backup_dir, bootloader, reconstructed, config,
                                                cur_target, device_serial=dev_serial)
    return RestorePlanInfo(
        cur_target, bootloader, reconstructed, 'flash_unpatch',
        f'从设备闪存重建的官方原厂基线（{cur_target.name} / {cur_target.build_string}）',
        directory, state, created, cur_target.build_string, cur_build_string,
    )


def _build_restore_image(stock_app: bytes, device_app: bytes, target: make_patch.Target | None) -> bytes:
    """Omit only whole sectors proven erased in both the snapshot and the verified stock image."""
    size = make_patch.APP_SIZE
    sector = dfu_flash.SECTOR
    dfu_flash.require(len(stock_app) == len(device_app) == size, '恢复需要两个完整的 App 区镜像')
    if target is not None:
        dfu_flash.require(digest(stock_app) in target.stock_shas, '原厂 App 摘要与目标构建不匹配')
        content = target.stock_content_end(stock_app) - make_patch.BASE
    else:
        verify_custom_stock_app(stock_app)
        content = len(stock_app.rstrip(b'\xff'))
    used = max(content, len(device_app.rstrip(b'\xff')))
    end = used + (-used % sector)
    dfu_flash.require(0 < content <= end <= size and end % sector == 0, '恢复范围越界或未对齐')
    dfu_flash.require(stock_app[end:] == device_app[end:] == b'\xff' * (size - end), '恢复范围外存在数据')
    return stock_app[:end]


def _is_verified_patch_of(device_app: bytes, stock_app: bytes, target: make_patch.Target,
                          *, allow_unregistered: bool = False) -> bool:
    """Return True only if `device_app` is genuinely a prior patch built on top of `stock_app` for `target`.

    By default, requires:
      1. Every byte before the target's runtime outside the exact known hook/call/init_table slots
         matches `stock_app` byte-for-byte.
      2. The active prefix + trailing 0xFF padding matches an exact `(length, sha256)` entry in
         the release history or the separate EP0 registry.
    Developer opt-in for unregistered builds never grants extra USB slots.
    """
    if len(device_app) != make_patch.APP_SIZE or len(stock_app) != make_patch.APP_SIZE:
        return False
    code_off = target.code_addr - make_patch.BASE
    allowed_offsets: set[int] = set()
    slot_addrs = [addr for _, addr, *_ in target.hooks] + [target.init_table[0]] + [addr for _, addr, *_ in target.calls]
    ep0_slots = make_patch.ep0_slots(device_app, target)
    if ep0_slots:
        if digest(stock_app) not in target.stock_shas:
            return False
        slot_addrs.extend(addr for addr, _ in ep0_slots)
    for addr in slot_addrs:
        off = addr - make_patch.BASE
        allowed_offsets.update(range(off, off + 4))
    for i in range(code_off):
        if i not in allowed_offsets and device_app[i] != stock_app[i]:
            return False
    if ep0_slots:  # Exact registered length, digest and erased tail verified by ep0_slots().
        return True
    for known_len, known_sha in target.known_patch_images:
        if (code_off < known_len <= len(device_app)
                and digest(device_app[:known_len]) == known_sha
                and device_app[known_len:] == b'\xff' * (len(device_app) - known_len)):
            return True
    if not allow_unregistered:
        return False
    tail = device_app[code_off:]
    trimmed = device_app.rstrip(b'\xff')
    if len(trimmed) <= code_off or all(b == 0xFF for b in tail[:64]):
        return False
    return all(device_app[a - make_patch.BASE:a - make_patch.BASE + 4] != stock_app[a - make_patch.BASE:a - make_patch.BASE + 4]
               for a in slot_addrs)


def resolve_stock_source(device_app: bytes, device_bootloader: bytes, backup_dir: Path, *,
                         allow_unregistered_patch: bool = False,
                         allow_unknown_bootloader: bool = False) -> tuple[make_patch.Target, bytes, bool]:
    """Decide which stock firmware image to patch (strict local offline check).

    Returns `(target, padded_stock_app, device_is_stock)`:
    - If `device_app` matches supported stock (possibly with inert runtime bytes), verifies bootloader sanity & stable
      fingerprint and returns `(target, padded, True)`.
    - If `device_app` is a registered official patch of a supported stock build (reconstructed byte-for-byte via
      `unpatch_to_stock` and verified by `_is_verified_patch_of`), verifies bootloader sanity (and compatibility with
      any existing local backup if present) and returns `(target, padded, False)` — enabling backup-free in-place
      upgrades from older patch releases (`v3 -> v4`) even on a new machine.
    - Raises `ValueError` for any unknown, mismatched, unregistered, or corrupted image.
    """
    unpatched: tuple[make_patch.Target, bytes, str] | None = None
    try:
        unpatched = make_patch.unpatch_to_stock(device_app)
    except ValueError:
        unpatched = None
    if unpatched is not None:
        target, padded, state = unpatched
        if state in ('stock', 'stock_with_tail'):
            verify_bootloader_sanity(device_bootloader, target, allow_unknown=allow_unknown_bootloader)
            return target, padded, True

    saved_app = backup_dir / 'app_8000_7F000.bin'
    if saved_app.is_file():
        bak_target, _bak_boot, bak_padded, _bak_cfg, _ = verify_backup_dir_any(
            backup_dir, expected_bootloader=device_bootloader, allow_custom_stock=True)
        if bak_target is not None and (unpatched is None or unpatched[0] == bak_target):
            verify_bootloader_sanity(device_bootloader, bak_target, allow_unknown=allow_unknown_bootloader)
            if _is_verified_patch_of(device_app, bak_padded, bak_target, allow_unregistered=allow_unregistered_patch):
                return bak_target, bak_padded, False
            raise ValueError(
                f'设备当前 App 区（SHA-256: {digest(device_app)}）既不是受支持的原厂构建，'
                f'也不是已登记的 {bak_target.name} 官方补丁镜像。\n'
                '为防止损坏镜像或未登记自编译版本被误覆盖，已安全中止写入（本次只读快照已保存）。\n'
                '如确为自编译开发者补丁，请先 `--restore` 恢复原厂或附加 `--allow-unregistered-patch`。'
            )

    if unpatched is not None:
        target, padded, state = unpatched
        verify_bootloader_sanity(device_bootloader, target, allow_unknown=allow_unknown_bootloader)
        if _is_verified_patch_of(device_app, padded, target, allow_unregistered=allow_unregistered_patch):
            return target, padded, False
        raise ValueError(
            f'设备当前 App 区（SHA-256: {digest(device_app)}）既不是受支持的原厂构建，'
            f'也不是已登记的 {target.name} 官方补丁镜像。\n'
            '为防止损坏镜像或未登记自编译版本被误覆盖，已安全中止写入（本次只读快照已保存）。\n'
            '如确为自编译开发者补丁，请先 `--restore` 恢复原厂或附加 `--allow-unregistered-patch`。'
        )

    dev_sha = digest(device_app)
    supported = '\n'.join(f'  - {t.name}: {t.build_string} (SHA-256 {t.sha256[:16]}...)' for t in make_patch.TARGETS)
    raise UnknownStockFirmwareError(
        f'无法识别键盘当前的屏幕固件（SHA-256: {dev_sha}），且备份目录 {backup_dir} 中没有匹配的受支持原厂备份。\n'
        f'为防止变砖，已安全中止写入（当前闪存已只读备份）。\n'
        f'当前支持的原厂构建：\n{supported}\n'
        f'欢迎带上此 SHA-256 与构建串提交「新固件适配」Issue。'
    )


def _cloud_stock_cache_path(target_name: str | None = None) -> Path:
    return dfu_ops.data_dir() / 'cache' / f'{target_name or OFFICIAL_CLOUD_STOCK_TARGET}.bin'


def _ui_pack_cache_path(pack_name: str) -> Path:
    return dfu_ops.data_dir() / 'cache' / f'{pack_name}.bin'


def download_official_ui_pack(pack_name: str, *, cache_path: Path | None = None,
                              url: str | None = None) -> tuple[make_patch.UiPack, bytes]:
    """Fetch an official external SPI flash UI resource pack and verify its exact SHA-256."""
    pack = make_patch.ui_pack_by_name(pack_name)
    fetch_url = url or pack.cdn_url
    dfu_flash.require(bool(fetch_url), f'官方屏幕 UI 资源包 {pack.name} 尚未配置官网 CDN 下载地址。')
    cache_file = cache_path or _ui_pack_cache_path(pack.name)
    print(f'  正在准备官方屏幕 UI 资源包（{pack.label}）…', flush=True)
    raw = fw_bundle.download_verified_asset(
        str(fetch_url),
        pack.raw_sha256,
        cache_file,
        max_bytes=dfu_flash.EXT_UI_LIMIT - dfu_flash.EXT_UI_BASE + fw_bundle.DFU_SUFFIX_LEN,
        timeout=120.0,
        label=f'官方屏幕 UI 资源包（{pack.name}）',
        check_cancelled=_check_cancelled,
    )
    payload, _ = fw_bundle.strip_dfu_suffix(raw, require_valid_crc=True)
    dfu_flash.require(digest(payload) == pack.payload_sha256,
                      f'官方屏幕 UI 资源包 {pack.name} 载荷校验失败，已安全中止写入。')
    return pack, raw


def resolve_external_ui_plan(
    target: make_patch.Target,
    *,
    device_ui_banner: str | None = None,
    ui_image_path: Path | None = None,
    bundle_path: Path | None = None,
    allow_cdn: bool = True,
) -> tuple[dfu_flash.ExternalUiPlan | None, str]:
    """Resolve whether an external UI resource pack should be flashed alongside `target`.

    Returns `(plan_or_none, reason)` where `reason` is one of:
      - `'none'`: target has no paired UI pack and no explicit UI image was given
      - `'up_to_date'`: device's external UI banner already matches `target`'s paired UI pack
      - `'local_file'`: verified from `ui_image_path`
      - `'local_bundle'`: verified from `bundle_path` (.zip or folder)
      - `'official_cdn'`: downloaded and verified from `UiPack.cdn_url`
    """
    paired = target.paired_ui_pack()
    raw: bytes | None = None
    reason = 'none'

    if ui_image_path is not None:
        if not ui_image_path.is_file():
            raise FileNotFoundError(f'未找到屏幕 UI 固件文件：{ui_image_path}')
        raw = ui_image_path.read_bytes()
        reason = 'local_file'
    elif bundle_path is not None:
        report = fw_bundle.inspect_bundle(bundle_path)
        uis = report.by_kind('screen_ui')
        if len(uis) > 1:
            raise ValueError(f'固件包 {bundle_path} 中包含多个屏幕 UI 文件，请明确指定其中一个。')
        if len(uis) == 1:
            raw = fw_bundle.load_bundle_bytes(bundle_path)[uis[0].source]
            reason = 'local_bundle'

    if raw is not None:
        plan = dfu_flash.ExternalUiPlan(raw)
        if paired is not None:
            dfu_flash.require(
                plan.sha256 == paired.payload_sha256,
                f'所选屏幕 UI 资源包（{plan.banner} / {plan.sha256[:16]}…）与目标 {target.name} 配套的 '
                f'{paired.name}（{paired.payload_sha256[:16]}…）不匹配，已拒绝混刷。',
            )
        if device_ui_banner and device_ui_banner.strip() == plan.banner.strip():
            return None, 'up_to_date'
        return plan, reason

    if paired is None:
        return None, 'none'
    if device_ui_banner and device_ui_banner.strip() == paired.banner.strip():
        return None, 'up_to_date'
    if allow_cdn and paired.cdn_url:
        _, cdn_raw = download_official_ui_pack(paired.name)
        return dfu_flash.ExternalUiPlan(cdn_raw), 'official_cdn'
    raise ValueError(
        f'目标固件 {target.name} 需要配套的外部 UI 资源包 {paired.name}（{paired.banner}），'
        '但当前设备 UI 版本不同且官方尚未公开其 CDN 下载地址；请通过 `--ui-image` 或本地官方固件包提供配套 UI 文件。'
    )


def download_official_cloud_stock(cache_path: Path | None = None,
                                  *, url: str | None = None,
                                  target_name: str | None = None) -> tuple[make_patch.Target, bytes]:
    """Fetch AULA's official cloud stock firmware and strictly verify its exact SHA-256."""
    resolved_name = target_name or OFFICIAL_CLOUD_STOCK_TARGET
    expected_target = make_patch.target_by_name(resolved_name)
    fetch_url = url or expected_target.cdn_url or (
        OFFICIAL_CLOUD_STOCK_URL if resolved_name == OFFICIAL_CLOUD_STOCK_TARGET else None
    )
    dfu_flash.require(bool(fetch_url), f'官方原厂基线 {expected_target.name} 尚未配置官网 CDN 下载地址。')
    cache_file = cache_path or _cloud_stock_cache_path(resolved_name)
    if cache_file.is_file():
        try:
            cached = cache_file.read_bytes()
            if expected_target.raw_sha256 and digest(cached) == expected_target.raw_sha256:
                t_cached, padded = make_patch.check_input(cached)
                if t_cached == expected_target:
                    return t_cached, padded
        except (OSError, ValueError):
            pass

    _check_cancelled()
    print(f'  正在从狼蛛官方服务器下载已验证的兼容原厂基线（{expected_target.build_string}）…', flush=True)
    req = urllib.request.Request(fetch_url, headers={'User-Agent': 'Mozilla/5.0'})
    buf = bytearray()
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            total = int(resp.headers.get('Content-Length') or 0)
            while True:
                _check_cancelled()
                chunk = resp.read(16384)
                if not chunk:
                    break
                buf.extend(chunk)
                if len(buf) > OFFICIAL_CLOUD_MAX_BYTES:
                    raise ValueError(f'官方固件响应体积异常（超过 {OFFICIAL_CLOUD_MAX_BYTES} 字节），已拒绝。')
                if total > 0:
                    pct = min(100, int(len(buf) * 100 / total))
                    _emit_progress('download', pct, f'下载官方原厂基线：{len(buf) // 1024} / {total // 1024} KB')
    except CancelledByUser:
        raise
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(
            f'从狼蛛官方服务器下载兼容原厂基线失败（{exc}）。\n'
            '本次未擦写设备，请检查网络连接后重试。'
        ) from exc

    raw = bytes(buf)
    actual_raw_sha = digest(raw)
    dfu_flash.require(
        expected_target.raw_sha256 is not None and actual_raw_sha == expected_target.raw_sha256,
        f'狼蛛官方服务器返回的原厂文件 SHA-256（{actual_raw_sha}）与已验证基线（{expected_target.raw_sha256}）不一致，已安全中止写入。',
    )
    target, padded = make_patch.check_input(raw)
    dfu_flash.require(target == expected_target and digest(padded) in expected_target.stock_shas,
                      '下载的官方原厂基线校验失败，已安全中止写入。')
    try:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache_file.with_suffix('.tmp')
        tmp.write_bytes(raw)
        os.replace(tmp, cache_file)
    except OSError:
        pass
    return target, padded


def _baseline_target(ui: make_patch.UiPack) -> make_patch.Target:
    """One unpatched baseline per supported external UI generation. Never switch UI in this flow."""
    matches = [t for t in make_patch.TARGETS if t.name in BASELINE_TARGETS and t.paired_ui_pack() == ui]
    dfu_flash.require(len(matches) == 1, '当前屏幕资源没有唯一匹配的官方基准，未写入。')
    return matches[0]


def _target_for_build(build: str) -> make_patch.Target:
    for t in make_patch.TARGETS:
        if build.split() == t.build_string.split():
            return t
    raise ValueError('当前构建未经适配，无法确认与官方基准兼容，未写入。')


def read_baseline_ui(session) -> make_patch.UiPack:
    """Identify the resource generation independently of a potentially damaged App."""
    banner = session.read_external_ui_header()
    pack = next((ui for ui in make_patch.UI_PACKS if ui.banner == banner), None)
    dfu_flash.require(pack is not None, '无法识别外部屏幕资源，未写入。')
    # Read exactly one validated UI payload. The gate permits reads only above the user media area.
    size = pack.payload_bytes
    data = session.read(pack.address, size + (-size % dfu_flash.SECTOR))
    dfu_flash.require(digest(data[:size]) == pack.payload_sha256, '外部屏幕资源校验失败，未写入。')
    return pack


def _public_baseline() -> bytes:
    expected = make_patch.target_by_name(OFFICIAL_CLOUD_STOCK_TARGET)
    target, stock = download_official_cloud_stock()
    dfu_flash.require(target == expected and digest(stock) == expected.sha256,
                      '官方公开版基准 SHA-256 不符，未写入。')
    return stock


@dataclass(frozen=True)
class PublicPair:
    """Hardware test only. Both directions must cover exactly the same UI sectors."""
    stock: bytes
    ui: dfu_flash.ExternalUiPlan
    original: dfu_flash.ExternalUiPlan
    snapshot: Path

    def verify(self) -> None:
        target = make_patch.target_by_name(OFFICIAL_CLOUD_STOCK_TARGET)
        old = make_patch.ui_pack_by_name('ui_20261111')
        paired = target.paired_ui_pack()
        dfu_flash.require(digest(self.stock) == target.sha256 and paired is not None
                          and self.ui.sha256 == paired.payload_sha256 and self.ui.banner == paired.banner
                          and self.ui.base == paired.address == old.address
                          and self.ui.sectors == self.original.sectors
                          and self.original.banner == old.banner
                          and digest(self.original.image[:old.payload_bytes]) == old.payload_sha256
                          and self.snapshot.read_bytes() == self.original.padded,
                          '公开版或外部资源备份校验失败，未写入。')


def _check_november_ui(data: bytes, ui: dfu_flash.ExternalUiPlan, installed: make_patch.UiPack) -> None:
    """Verify the November UI and every extra byte within the longer 419 erase span."""
    dfu_flash.require(installed.name == 'ui_20261111' and installed.address == ui.base
                      and installed.payload_bytes <= len(ui.padded), '未找到配套的 11 月内测版资源。')
    size = installed.payload_bytes
    dfu_flash.require(len(data) == len(ui.padded) and digest(data[:size]) == installed.payload_sha256,
                      '两次读取的屏幕资源不一致，未写入。')
    # A previous factory installation may have left intact 419 sectors past the shorter November pack.
    tail = size
    if digest(data[:size + fw_bundle.DFU_SUFFIX_LEN]) == installed.raw_sha256:
        tail += fw_bundle.DFU_SUFFIX_LEN
    # The test keyboard still had a factory DFU trailer beyond the end of the November UI.
    # Pin the entire leftover (erased padding, unchanged 419 data, trailer and sector padding).
    # This is only a snapshot fingerprint. Never treat that obsolete suffix as a valid download.
    factory_tail_sha = '91bb5b8d307fc1b0566fd5d94098fce52f52a424a6a27369a8252cb26b10dbbf'
    boundary = tail + (-tail % dfu_flash.SECTOR)
    known_tail = data[tail:boundary] == b'\xff' * (boundary - tail) and all(
        data[i:i + dfu_flash.SECTOR] in (b'\xff' * dfu_flash.SECTOR, ui.padded[i:i + dfu_flash.SECTOR])
        for i in range(boundary, len(data), dfu_flash.SECTOR)
    )
    dfu_flash.require(known_tail or digest(data[tail:]) == factory_tail_sha,
                      '屏幕资源尾部存在未知数据，未写入。')


def _save_ui_snapshot(directory: Path, data: bytes) -> Path:
    path = directory / 'external_ui_70080000.bin'
    with path.open('xb') as out:
        out.write(data)
        out.flush()
        os.fsync(out.fileno())
    path.with_suffix('.sha256').write_text(digest(data) + '\n', encoding='ascii')
    return path


def snapshot_public_pair(session, directory: Path, stock: bytes, ui: dfu_flash.ExternalUiPlan,
                         installed: make_patch.UiPack) -> PublicPair:
    """Save all bytes about to be erased, including the old pack's padding and the longer 419 tail."""
    data = session.read(ui.base, len(ui.padded))
    _check_november_ui(data, ui, installed)
    path = _save_ui_snapshot(directory, data)
    pair = PublicPair(stock, ui, dfu_flash.ExternalUiPlan(data), path)
    pair.verify()
    return pair


@dataclass(frozen=True)
class BetaV6Pair:
    """Return a public test device to its own verified November V6 snapshot in one flash."""
    image: bytes
    ui: dfu_flash.ExternalUiPlan
    original: dfu_flash.ExternalUiPlan
    snapshot: Path

    def verify(self) -> None:
        target, stock, state = make_patch.unpatch_to_stock(self.image.ljust(make_patch.APP_SIZE, b'\xff'))
        dfu_flash.require(target.name == 'beta_20261111_0021' and state == 'patched'
                          and digest(self.image) == make_patch.approved_sha(target, stock, version=6),
                          '内测版 V6 发布摘要不匹配，未写入。')
        public = make_patch.target_by_name(OFFICIAL_CLOUD_STOCK_TARGET).paired_ui_pack()
        dfu_flash.require(self.original.sha256 == public.payload_sha256
                          and self.original.padded == self.snapshot.read_bytes()
                          and self.original.sectors == self.ui.sectors,
                          '公开版资源回滚快照不匹配，未写入。')
        _check_november_ui(self.ui.image, self.original, target.paired_ui_pack())


def _load_beta_v6(directory: Path, backup: Path, public_ui: dfu_flash.ExternalUiPlan,
                  *, boot=None, serial=None, config=None) -> tuple[bytes, bytes]:
    """Regenerate the release from verified stock. Never flash an arbitrary snapshot."""
    target, saved_boot, stock, saved_config = verify_backup_dir(
        backup, expected_bootloader=boot, expected_serial=serial, require_manifest=True,
        expected_config_sha=digest(config) if config is not None else None)
    dfu_flash.require(target.name == 'beta_20261111_0021', '请选择此屏幕的 11 月内测原版备份。')
    if boot is not None:
        meta = json.loads((backup / 'backup_meta.json').read_text('utf-8'))
        dfu_flash.require(meta.get('device_serial') == (serial or '') and boot == saved_boot and config == saved_config,
                          '当前屏幕序列号、引导程序或配置与内测备份不一致，未写入。')
    verify_bootloader_sanity(saved_boot, target)
    with tempfile.TemporaryDirectory() as outdir:
        image, _ = _build_release(stock, target, Path(outdir), use_prebuilt=True, allow_unapproved=False, version=6)
    for (name, _), expected in zip(BACKUP_FILES, (saved_boot, image.ljust(make_patch.APP_SIZE, b'\xff'), saved_config)):
        dfu_flash.require((directory / name).read_bytes() == expected,
                          f'内测版快照 {name} 与原机备份或正式 V6 不符，未写入。')
    path = directory / 'external_ui_70080000.bin'
    data = path.read_bytes()
    dfu_flash.require(digest(data) == path.with_suffix('.sha256').read_text('ascii').strip(),
                      '内测版资源快照摘要不一致，未写入。')
    _check_november_ui(data, public_ui, target.paired_ui_pack())
    return image, data


def _paired_local_stock(directory: Path, target: make_patch.Target, boot: bytes,
                        serial: str | None) -> tuple[Path, bytes]:
    """A damaged private build needs one unambiguous verified original for this device."""
    matches = {}
    for row in discover_backups(directory):
        if not serial or row.get('target') != target.name or not row.get('valid'):
            continue
        path = Path(row['path'])
        if not (path / 'backup_meta.json').is_file():
            continue
        try:
            t, _, stock, _ = verify_backup_dir(path, expected_bootloader=boot,
                                                expected_serial=serial, require_manifest=True)
        except (OSError, ValueError):
            continue
        if t == target:
            matches[digest(stock)] = path, stock
    dfu_flash.require(len(matches) == 1, '未找到唯一匹配此屏幕的内测版原厂备份，不能混刷公开版。未写入。')
    return next(iter(matches.values()))


def _baseline_plan(device_app: bytes, ui: make_patch.UiPack, *, public: bytes | None = None,
                   hid_build: str | None = None, backup_dir: Path | None = None,
                   boot: bytes | None = None, config: bytes | None = None,
                   serial: str | None = None) -> RestorePlanInfo:
    target = _baseline_target(ui)
    dfu_flash.require(len(device_app) == make_patch.APP_SIZE, '需要完整的 App 快照。')
    if boot is not None:
        verify_bootloader_sanity(boot, target)
    try:
        original, original_stock, state = make_patch.unpatch_to_stock(device_app)
    except ValueError:
        original, original_stock, state = None, None, 'unknown'
    banner = original.build_string if original else extract_build_string(device_app)
    if banner != '未知原厂版本':
        dfu_flash.require(_target_for_build(banner).paired_ui_pack() == ui,
                          '片内 App 与外部屏幕资源不匹配，已拒绝跨版本混刷。')
    if hid_build is not None:
        dfu_flash.require(_target_for_build(hid_build).paired_ui_pack() == ui and
                          (banner == '未知原厂版本' or banner.split() == hid_build.split()),
                          '进入升级模式前后构建或屏幕资源不一致，未写入。')
    saved, created = None, False
    if original is not None and backup_dir is not None:
        assert boot is not None and config is not None
        saved, created = ensure_verified_backup(backup_dir, boot, original_stock, config, original,
                                                device_serial=serial)
    if target.name == OFFICIAL_CLOUD_STOCK_TARGET:
        stock = _public_baseline() if public is None else public
        label = '狼蛛官方公开版（云端 420）'
    else:
        stock = original_stock
        if stock is None:
            dfu_flash.require(backup_dir is not None and boot is not None,
                              '内测版 App 已损坏，需要此屏幕匹配的内测版原厂备份。')
            saved, stock = _paired_local_stock(backup_dir, target, boot, serial)
        label = '与屏幕资源匹配的官方内测原版'
    dfu_flash.require(digest(stock) in target.stock_shas and make_patch.check_input(stock)[0] == target,
                      '官方基准校验未通过，未写入。')
    return RestorePlanInfo(target, boot or b'', stock, 'baseline', label, saved, state, created,
                           target.build_string, banner)


def _verify_baseline_rollback(restore: RestorePlanInfo, snapshot: Path, device_app: bytes, config: bytes,
                              serial: str | None, image: bytes) -> bytes:
    """Recheck originals after confirmation. A damaged snapshot is never a rollback image."""
    for (name, _), expected in zip(BACKUP_FILES, (restore.ref_boot, device_app, config)):
        dfu_flash.require((snapshot / name).read_bytes() == expected, '刷前快照已变化，未写入。')
    if restore.backup_dir is None:
        return image  # Nothing usable survived. Only retry the exact, confirmed official image.
    target, _, stock, _ = verify_backup_dir(
        restore.backup_dir, expected_bootloader=restore.ref_boot, expected_serial=serial, require_manifest=True,
        expected_config_sha=digest(config) if restore.device_state != 'unknown' else None,
    )
    expected = (make_patch.unpatch_to_stock(device_app)[1] if restore.device_state != 'unknown'
                else restore.stock_app)
    dfu_flash.require(stock == expected, '原机备份在确认后发生变化，未写入。')
    rollback = _build_restore_image(stock, device_app, target)
    return rollback.ljust(len(image), b'\xff')


def _verify_baseline_boot(target: make_patch.Target, first: dict | None = None) -> dict:
    if first is None:
        path = wait_for_normal_hid(cancellable=True)
        first = probe_hid_screen()
        dfu_flash.require(first and first.get('path') == path, '官方基准启动期间屏幕接口变化，未通过验收。')
    _record_reply('baseline_hello', first)
    dfu_flash.require(first.get('model') == SCREEN_MODEL and first.get('realtime') is False
                      and (first.get('build') or '').split() == target.build_string.split(),
                      '重启后的型号、构建或补丁状态与官方基准不一致，未通过验收。')
    observe_release_startup(first, target.build_string)
    _record_reply('baseline_verified', first)
    return first


def _dry_baseline(data: bytes, ui_path: Path | None) -> int:
    device = data if len(data) == make_patch.APP_SIZE else data.ljust(make_patch.APP_SIZE, b'\xff')
    if ui_path is None:
        ui = make_patch.unpatch_to_stock(device)[0].paired_ui_pack()
        dfu_flash.require(ui is not None, '缺少匹配的外部屏幕资源。')
    else:
        plan = dfu_flash.ExternalUiPlan(ui_path.read_bytes())
        ui = next((pack for pack in make_patch.UI_PACKS if plan.sha256 == pack.payload_sha256), None)
        dfu_flash.require(ui is not None, '未登记的屏幕资源。')
    result = _baseline_plan(device, ui)
    image = _build_restore_image(result.stock_app, device, result.target)
    print(json.dumps(dict(mode='restore', restore_source='baseline', target=result.target.name,
                          ui_pack=ui.name, ui_verified=ui_path is not None, device_state=result.device_state,
                          stock_sha256=digest(result.stock_app), sha256=digest(result.stock_app),
                          sectors=0 if result.stock_app == device else len(dfu_flash.Plan(image).sectors)),
                     ensure_ascii=False, indent=2))
    return 0


@dataclass(frozen=True)
class PatchSourceInfo:
    target: make_patch.Target
    build_stock_app: bytes       # verified stock image used to build/apply our open-source patch
    rollback_stock_app: bytes    # user's own verified original stock image archived at `backup_dir`
    backup_dir: Path
    rollback_is_custom: bool
    source_kind: str             # 'device_stock' | 'device_patch' | 'official_cloud_cdn' | 'official_base_upgrade'
    device_build_string: str
    backup_saved_new: bool


def resolve_patch_source(device_app: bytes, bootloader: bytes, config: bytes, backup_dir: Path, *,
                         dev_serial: str | None = None,
                         allow_unregistered_patch: bool = False,
                         allow_unknown_bootloader: bool = False,
                         allow_cloud_fallback: bool = True,
                         allow_base_upgrade: bool = True,
                         hid_was_realtime: bool = False,
                         hid_stock_info: dict | None = None,
                         transient_rollback_dir: Path | None = None) -> PatchSourceInfo:
    """Resolve the patch build input + permanent verified rollback backup for `device_app`.

    1. Known stock (`factory` or `cloud`): archives stock backup, patches in place.
    2. Registered official patch (`v3k`/`v3l`/`v4`, even without prior local backup!):
       uses the live device's own verified reconstructed stock (`stock_app`) as both build input
       and rollback image (never risking cross-keyboard `custom_stock` rollback!), while preserving
       any existing verified user backup directory on disk untouched.
    3. Genuinely unknown, CRC-verified unpatched AULA stock firmware on a STRICTLY verified Bootloader
       (`ae48c257...`, never relaxed by `--allow-unknown-bootloader`, Option C):
       requires BOTH full-image USB DFU 1.1 CRC-32 verification AND live pre-DFU HID confirmation
       (unpatched `ZG06_2.31_V2.0` whose live build string matches Flash), archives the user's OWN
       original stock (`custom_stock`) + independent trusted digest registry FIRST, downloads and
       SHA-verifies AULA's official `cloud_20260906_2047` baseline from AULA CDN, and builds our
       open-source patch locally while locking the user's own original stock as rollback.
    """
    try:
        target, stock_app, device_is_stock = resolve_stock_source(
            device_app, bootloader, backup_dir,
            allow_unregistered_patch=allow_unregistered_patch,
            allow_unknown_bootloader=allow_unknown_bootloader,
        )
    except UnknownStockFirmwareError:
        if not allow_cloud_fallback:
            raise
        if hid_was_realtime:
            raise ValueError(
                '屏幕在进入 DFU 前已报告运行实时补丁，但当前闪存未能匹配任何已登记官方补丁（疑似损坏或未登记自编译版本），'
                '已安全中止写入并拒绝当作原厂固件存档（本次只读快照已保存）。'
            )
        if not (isinstance(hid_stock_info, dict)
                and hid_stock_info.get('realtime') is False
                and str(hid_stock_info.get('model') or '') == 'ZG06_2.31_V2.0'):
            raise ValueError(
                '设备已在 DFU 模式且闪存为未适配版本，无法通过开机 HID 核验其运行状态与型号（ZG06_2.31_V2.0）。\n'
                '为防止将异常/损坏闪存当作原厂备份，请先重新插拔键盘回到正常开机状态后再点击一键刷入（已保存只读快照）。'
            )
        # Option C strictly requires a known verified Bootloader (never relaxed by --allow-unknown-bootloader).
        cloud_target = make_patch.target_by_name(OFFICIAL_CLOUD_STOCK_TARGET)
        verify_bootloader_sanity(bootloader, cloud_target, allow_unknown=False)
        device_build = verify_custom_stock_app(device_app)
        hid_build = str(hid_stock_info.get('build') or '').strip()
        dfu_flash.require(
            bool(hid_build) and hid_build == device_build,
            f'设备开机 HID 构建串（{hid_build or "空"}）缺失或与 DFU 闪存内构建串（{device_build}）不一致，已安全中止写入。',
        )
        # Refuse downgrading a newer unrecognized official build (e.g. newer beta/release whose external
        # SPI flash UI pack or keyboard MCU may have changed) to the older cloud baseline.
        if is_newer_than_baseline(device_build, cloud_target.build_string):
            raise ValueError(
                f'检测到更新的未适配官方固件（{device_build}），高于当前云端回退基线（{cloud_target.build_string}）。\n'
                '为防止仅降级屏幕片内 App 导致与新版外部 UI 资源包或键盘主控不兼容（如旋转旋钮触发重启），'
                '已安全中止写入（未擦写设备，本次只读快照已保存）。\n'
                '请更新到支持该固件的最新版 Neos75 屏幕软件，或携带此构建串与 SHA-256 提交「新固件适配」Issue。'
            )
        saved_dir, saved_new = ensure_verified_backup(
            backup_dir, bootloader, device_app, config, None,
            device_serial=dev_serial, build_string=device_build,
        )
        print(f'  检测到未单独适配的原厂版本（{device_build}，DFU CRC-32 与 Bootloader 指纹均校验通过）。', flush=True)
        print(f'  已先完整备份你的原厂固件到：{saved_dir}', flush=True)
        c_target, c_padded = download_official_cloud_stock()
        return PatchSourceInfo(
            target=c_target,
            build_stock_app=c_padded,
            rollback_stock_app=device_app,
            backup_dir=saved_dir,
            rollback_is_custom=True,
            source_kind='official_cloud_cdn',
            device_build_string=device_build,
            backup_saved_new=saved_new,
        )

    def _maybe_upgrade_base(info: PatchSourceInfo) -> PatchSourceInfo:
        up_target = active_upgrade_target() if allow_base_upgrade else None
        if up_target is None or up_target.name == info.target.name:
            return info
        # Seamless official CDN base upgrade strictly requires a verified compatible Bootloader.
        verify_bootloader_sanity(bootloader, up_target, allow_unknown=False)
        print(
            f'  检测到官方新基线版本（{up_target.label or up_target.name} / {up_target.build_string}），'
            '将自动下载校验并无缝升级（原厂备份已保留）。',
            flush=True,
        )
        up_t, up_padded = download_official_cloud_stock(target_name=up_target.name)
        return PatchSourceInfo(
            target=up_t,
            build_stock_app=up_padded,
            rollback_stock_app=info.rollback_stock_app,
            backup_dir=info.backup_dir,
            rollback_is_custom=info.rollback_is_custom,
            source_kind='official_base_upgrade',
            device_build_string=info.device_build_string,
            backup_saved_new=info.backup_saved_new,
        )

    if device_is_stock:
        saved_dir, saved_new = ensure_verified_backup(
            backup_dir, bootloader, stock_app, config, target, device_serial=dev_serial,
        )
        return _maybe_upgrade_base(PatchSourceInfo(
            target=target,
            build_stock_app=stock_app,
            rollback_stock_app=stock_app,
            backup_dir=saved_dir,
            rollback_is_custom=False,
            source_kind='device_stock',
            device_build_string=target.build_string,
            backup_saved_new=saved_new,
        ))

    # Upgrading an existing registered patch (`v3 -> v4`, etc.):
    # - If `backup_dir` already holds a verified matching backup of this exact `target`, reuse it directly.
    # - If `backup_dir` already holds a verified `custom_stock` backup (from an earlier Option C flash),
    #   stage the live device's reconstructed `stock_app` rollback in `transient_rollback_dir` (inside
    #   `*_runs/`) instead of creating a competing permanent sibling backup next to `backup_dir`, so future
    #   `--restore` sees only the user's own `custom_stock` backup cleanly without false ambiguity!
    # - If no backup exists yet on this PC, archive the reconstructed stock permanently to `backup_dir`.
    if (backup_dir / 'app_8000_7F000.bin').is_file():
        bak_target, _bak_boot, bak_app, _bak_cfg, _ = verify_backup_dir_any(
            backup_dir,
            expected_bootloader=bootloader,
            allow_custom_stock=True,
        )
        if bak_target == target and digest(bak_app) == digest(stock_app):
            return _maybe_upgrade_base(PatchSourceInfo(
                target=target,
                build_stock_app=stock_app,
                rollback_stock_app=bak_app,
                backup_dir=backup_dir,
                rollback_is_custom=False,
                source_kind='device_patch',
                device_build_string=target.build_string,
                backup_saved_new=False,
            ))
        if bak_target is None and transient_rollback_dir is not None:
            rb_dir, _ = ensure_verified_backup(
                transient_rollback_dir, bootloader, stock_app, config, target, device_serial=dev_serial,
            )
            return _maybe_upgrade_base(PatchSourceInfo(
                target=target,
                build_stock_app=stock_app,
                rollback_stock_app=stock_app,
                backup_dir=rb_dir,
                rollback_is_custom=False,
                source_kind='device_patch',
                device_build_string=target.build_string,
                backup_saved_new=False,
            ))

    saved_dir, saved_new = ensure_verified_backup(
        backup_dir, bootloader, stock_app, config, target, device_serial=dev_serial,
    )
    return _maybe_upgrade_base(PatchSourceInfo(
        target=target,
        build_stock_app=stock_app,
        rollback_stock_app=stock_app,
        backup_dir=saved_dir,
        rollback_is_custom=False,
        source_kind='device_patch',
        device_build_string=target.build_string,
        backup_saved_new=saved_new,
    ))


def _pad_patch_write_image(image: bytes, device_app: bytes) -> bytes:
    """Extend a trimmed patch image with 0xFF only when `device_app` has leftover data past it."""
    sector = dfu_flash.SECTOR
    dev_used = len(device_app.rstrip(b'\xff'))
    img_end = len(image) + (-len(image) % sector)
    if dev_used <= img_end:
        return image
    target_end = dev_used + (-dev_used % sector)
    dfu_flash.require(target_end <= make_patch.APP_SIZE, '待清理闪存范围越界')
    return image + b'\xff' * (target_end - len(image))


def dump_flash_regions(session: dfu_flash.Session, out_dir: Path) -> tuple[bytes, bytes, bytes]:
    """Read-only dump of bootloader, app, and config via validated `flash.Session`."""
    out_dir.mkdir(parents=True, exist_ok=True)
    bootloader = session.read(0, dfu_flash.BASE)
    app = session.read(dfu_flash.BASE, dfu_flash.LIMIT - dfu_flash.BASE)
    config = session.read(dfu_flash.LIMIT, dfu_flash.SECTOR)
    (out_dir / 'bootloader_0000_8000.bin').write_bytes(bootloader)
    (out_dir / 'app_8000_7F000.bin').write_bytes(app)
    (out_dir / 'config_7F000_80000.bin').write_bytes(config)
    hashes = {
        'bootloader_0000_8000.bin': digest(bootloader),
        'app_8000_7F000.bin': digest(app),
        'config_7F000_80000.bin': digest(config),
    }
    (out_dir / 'sha256.json').write_text(json.dumps(hashes, indent=2) + '\n', encoding='utf-8')
    return bootloader, app, config


def pause_service() -> tuple[object | None, str | None, str | None]:
    """Stop the runner, confirm HID release, and preserve whether it was connected or still waiting."""
    try:
        from neos75screen.service.client import Client, ServiceUnavailable
        from neos75screen.service.paths import discovery_file
    except Exception:  # noqa: BLE001
        return None, None, None
    try:
        client = Client.discover(timeout=20.0)
    except ServiceUnavailable as exc:
        # Distinguish "service not running" from "service process is alive but timed out / unresponsive".
        sf = discovery_file()
        if sf.is_file():
            try:
                info = json.loads(sf.read_text(encoding='utf-8'))
                pid = int(info.get('pid') or 0)
            except Exception:  # noqa: BLE001
                pid = 0
            if pid and dfu_ops.pid_alive(pid):
                raise RuntimeError(
                    f'检测到本地屏幕服务 neos75d（PID {pid}）仍在运行，但健康检查超时或无响应：{exc}\n'
                    '为避免双进程争抢屏幕 USB 设备，已安全中止。请先完全退出 Neos75 屏幕桌面软件后重试。'
                ) from exc
        return None, None, None
    status = client.get('/api/status')
    if (status.get('service') or {}).get('fake'):
        raise DisplayUnverified('模拟设备无法验证真机显示，请退出模拟模式。')
    previous_session = (status.get('device') or {}).get('session_id')
    runner_state = (status.get('runner') or {}).get('state')
    dev_state = (status.get('device') or {}).get('state')
    if runner_state in ('starting', 'running', 'waiting') or dev_state not in (None, 'idle', 'disconnected'):
        print('  检测到本地屏幕服务 neos75d 正在占用屏幕，先暂停显示并等待 USB 设备释放…', flush=True)
        client.post('/api/runner/stop')
        deadline = time.monotonic() + 16.0
        while time.monotonic() < deadline:
            cur = client.get('/api/status')
            r_state = (cur.get('runner') or {}).get('state')
            d_state = (cur.get('device') or {}).get('state')
            if r_state == 'stopped' and d_state in (None, 'idle', 'disconnected'):
                if runner_state == 'running' and dev_state == 'connected':
                    return client, 'running', previous_session
                pending = runner_state in ('starting', 'running', 'waiting')
                return client, 'waiting' if pending else None, previous_session
            time.sleep(0.3)
        raise RuntimeError(
            '本地屏幕服务 neos75d 未在超时内释放屏幕设备（runner 未停止）。'
            '请先关闭 Neos75 屏幕桌面软件后重试，避免双进程争抢 USB。'
        )
    return client, None, previous_session


def resume_service(client: object | None, was_running: bool) -> None:
    if client is None or not was_running:
        return
    try:
        client.post('/api/runner/start')  # type: ignore[attr-defined]
        print('  已自动恢复本地屏幕服务 neos75d 显示。', flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f'  提示：请手动在 Neos75 屏幕桌面端点击「开始显示」（{exc}）。', flush=True)


def ensure_aula_hub_closed() -> None:
    while _aula_hub_running():
        if _GUI is not None:
            action = _GUI.prompt(
                'aula_hub',
                '请先完全退出 Aula Hub',
                '检测到官方驱动 Aula Hub 正在运行。刷写前请先在系统托盘右键彻底退出 Aula Hub，避免两个程序争抢 USB 屏幕设备。',
            )
            if action != 'continue':
                raise RuntimeError('用户取消（Aula Hub 仍在运行）')
            continue
        print('  警告：检测到 Aula Hub 正在运行！刷写前请先完全退出 Aula Hub（托盘右键退出），避免争抢 USB 设备。',
              flush=True)
        ans = input('  退出 Aula Hub 后按回车继续（输入 q 退出）：').strip().lower()
        if ans == 'q':
            raise RuntimeError('用户取消（Aula Hub 仍在运行）')


def probe_hid_screen() -> dict | None:
    from neos75screen import Screen, open_transport
    path = unique_screen_path()
    if path is None:
        return None
    with Screen(open_transport(path)) as screen:
        ver = screen.version()
        hello = screen.hello()
        return dict(path=path, model=ver.model, build=ver.build, realtime=bool(hello.realtime),
                    flags=int(hello.flags), flags2=int(hello.flags2), proto_version=int(hello.proto_version),
                    patch_version=int(hello.patch_version))


def _require_no_screen_hid() -> None:
    if unique_screen_path() is not None:
        raise RuntimeError('同时检测到正常屏幕接口和 DFU 升级接口，已停止操作，未写入。'
                           '请确认只连接了一把键盘，待屏幕状态稳定后重新检查。')


def verify_confirmed_dfu_device(expected):
    """Re-enumerate before erase. The writer keeps the original device reference from backup."""
    _, dev = find_dfu_device()
    if dev is None:
        raise RuntimeError('确认后 DFU 设备已断开，已停止写入。')
    _require_no_screen_hid()
    actual = _dfu_identity(dev)
    _check_dfu_identity(expected, actual)
    if expected['address'] is not None and actual['address'] != expected['address']:
        raise RuntimeError('确认期间 DFU 设备重新枚举，USB 地址已变化。请重新运行刷写流程。')


def find_dfu_device():  # noqa: ANN201
    """Return `(backend, device)` if exactly one DFU screen (5542:1000) is attached, else `(backend, None)`."""
    import usb.backend.libusb1
    import usb.core
    backend = usb.backend.libusb1.get_backend(find_library=dfu_ops.find_libusb_library)
    dfu_flash.require(backend is not None, 'libusb 后端不可用，请确认已安装 tools/requirements-flash.txt')
    devices = list(usb.core.find(find_all=True, idVendor=0x5542, idProduct=0x1000, backend=backend))
    if not devices:
        return backend, None
    dfu_flash.require(len(devices) == 1, f'检测到 {len(devices)} 个 DFU 屏幕设备，请只连接一把 Neos75 键盘')
    return backend, devices[0]


def probe_dfu(*, log_errors: bool = True):
    """Supplement initial discovery only. Validation and writing always require a real libusb device."""
    backend, dev = find_dfu_device()
    problem = None
    if sys.platform == 'win32' and dev is None:
        try:
            problem = dfu_ops.windows_dfu_problem()
        except OSError as exc:
            # Optional diagnostics must not prevent normal HID discovery or libusb retries.
            if log_errors:
                print(f'  无法查询 Windows DFU 设备状态：{exc}', file=sys.stderr, flush=True)
    return backend, dev, problem


def _require_no_dfu() -> None:
    """Never use a previous HID response to dismiss a newly enumerated bootloader."""
    _, dev, problem = probe_dfu()
    if dev is not None or problem is not None:
        raise RuntimeError('读取屏幕状态后仍检测到 DFU（5542:1000），无法确认正常启动。'
                           '请确认只连接了一把键盘。' + DFU_WAIT_HINT)


def _bind_driver(mode: str) -> None:
    label = '恢复屏幕 HID 驱动' if mode == 'hid' else '安装升级接口 WinUSB 驱动'
    _check_cancelled()
    _emit_progress('driver', 5, f'正在{label}，请在 Windows 授权窗口中确认。')
    try:
        screen_driver.bind(mode)
    except screen_driver.AuthorizationCancelled as exc:
        raise CancelledByUser('已取消驱动授权，未写入固件。') from exc
    finally:
        _emit_progress('driver', 100, '驱动检查结束')
    _check_cancelled()


def open_dfu_with_driver_help(wait_s: float = DFU_WAIT_S, *, allow_ext_ui_read: bool = False):  # noqa: ANN201
    """Wait for a unique DFU screen and open a validated read-only session.

    Only a confirmed missing driver triggers installation. Never substitute a PnP
    device instance for libusb, including after the driver installation.
    """
    driver_attempted = False
    previous = None
    deadline = time.monotonic() + wait_s
    print(f'  等待屏幕升级接口 DFU 5542:1000（最长 {wait_s:g} 秒）…', flush=True)
    while True:
        _check_cancelled()
        backend, dev, problem = probe_dfu(log_errors=previous is None)
        # Record transitions, including a short-lived DFU device, without logging device instance IDs.
        state = (dev is not None, problem)
        if state != previous:
            status = 'libusb 已找到' if dev is not None else 'libusb 未找到'
            if sys.platform == 'win32' and dev is None:
                status += '，Windows 未确认设备' if problem is None else '，Windows 已识别'
                if problem:
                    status += f'（设备管理器代码 {problem}）'
            print(f'  DFU 5542:1000 — {status}', flush=True)
            previous = state
        if dev is None:
            if problem == dfu_ops.CM_PROB_FAILED_INSTALL:
                reason = f'Windows 设备管理器代码 {problem}，libusb 未列出 DFU 5542:1000'
            elif time.monotonic() < deadline:
                time.sleep(0.4)
                continue
            elif problem is not None:
                status = f'，设备管理器代码 {problem}' if problem else ''
                raise DfuConnectionTimeout(
                    f'Windows 已识别屏幕升级接口（5542:1000{status}），但刷写工具无法连接，未写入固件。'
                    '请退出 Aula Hub 和其他刷写工具，检查设备管理器中的设备状态后重试。'
                )
            else:
                raise DfuConnectionTimeout(
                    '等待屏幕升级接口（DFU 5542:1000）超时，未写入固件。'
                    '请退出 Aula Hub，等屏幕恢复显示 20 秒后重试。'
                )
        else:
            try:
                read_options = {'allow_ext_ui_read': True} if allow_ext_ui_read else {}
                session = dfu_flash.Session(backend, dev, allow_config_prepare=sys.platform == 'darwin', **read_options)
                break
            except (NotImplementedError, OSError) as exc:
                kind, hint = dfu_ops.classify_dfu_open_error(exc, sys.platform)
                if kind == 'disconnected' and time.monotonic() < deadline:
                    time.sleep(0.4)
                    continue
                if kind != 'driver_missing':
                    raise RuntimeError(f'{hint}（{exc}）') from exc
                # libusb's NOT_SUPPORTED also occurs with an existing driver or a stale handle.
                if dfu_ops.windows_dfu_problem() != dfu_ops.CM_PROB_FAILED_INSTALL:
                    if time.monotonic() < deadline:
                        time.sleep(0.4)
                        continue
                    raise DfuConnectionTimeout('无法确认升级接口 5542:1000 缺少驱动，请勿替换现有驱动。') from exc
                reason = str(exc)
        if driver_attempted:
            if time.monotonic() >= deadline:
                raise DfuConnectionTimeout('升级驱动未就绪，已停止重试。请保持供电，等待屏幕启动。')
            time.sleep(0.4)
            continue
        print(f'  {reason}，正在为屏幕升级接口安装 Windows 自带驱动。', flush=True)
        _bind_driver('dfu')
        driver_attempted = True
        deadline = time.monotonic() + wait_s
    try:
        session.validate()
        session.idle()
        return backend, dev, session
    except BaseException:
        try:
            session.close()
        except Exception:  # noqa: BLE001
            pass
        raise


def _write_session(backend, dev, plan, *, extra_plans=()):
    kwargs = {}
    if extra_plans:
        kwargs['extra_plans'] = extra_plans
    if sys.platform == 'darwin':
        kwargs['require_configured'] = True
    return dfu_flash.Session(backend, dev, plan, **kwargs)


def write_image_with_recovery(backend, dev, image: bytes, stock_backup: bytes,
                              ref_bootloader: bytes, backup_dir: Path | None,
                              *, pair: PublicPair | BetaV6Pair | None = None) -> FlashOutcome:  # noqa: ANN001
    """Flash `image` (and optionally its verified UI) using `flash.Session`;
    auto-restore `stock_backup` ONLY if an erase was actually attempted AND readback was not yet verified.

    Rollback first tries the SAME already-open USB session; if it must reopen, it requires matching
    physical USB identity AND compatible bootloader readback before issuing any erase.
    """
    dev_ident = _dfu_identity(dev)
    plan = dfu_flash.Plan(image)
    restore_plan = dfu_flash.Plan(stock_backup)
    if pair is not None:
        pair.verify()
        reverse = isinstance(pair, BetaV6Pair)
        prior = make_patch.target_by_name(OFFICIAL_CLOUD_STOCK_TARGET if reverse else 'beta_20261111_0021')
        expected = pair.image.ljust(make_patch.APP_SIZE, b'\xff') if reverse else pair.stock
        dfu_flash.require(plan.padded.ljust(make_patch.APP_SIZE, b'\xff') == expected
                          and digest(restore_plan.padded.ljust(make_patch.APP_SIZE, b'\xff')) in prior.stock_shas
                          and restore_plan.sectors == plan.sectors, '两套屏幕固件与回滚范围不匹配，未写入。')
    rollback_ui = (pair.original,) if pair else ()
    session = _write_session(backend, dev, plan, extra_plans=(pair.ui,) if pair else ())
    outcome = FlashOutcome()
    session_closed = False
    def _on_flash_progress(stage: str, idx: int, total: int, addr: int | None) -> None:
        if stage == 'write':
            pct = idx * 85.0 / max(1, total)
            region = 'UI' if (addr is not None and addr >= dfu_flash.EXT_UI_BASE) else 'App'
            _emit_progress('flash', pct, f'正在安全写入 {region} 扇区 {idx} / {total}（0x{addr:05X}）…')
        elif stage == 'readback':
            _emit_progress('flash', 90.0, '正在逐字节全量回读校验…')
        elif stage == 'manifest':
            _emit_progress('flash', 98.0, '回读完全一致，正在退出 DFU 重启屏幕…')

    try:
        session.validate()
        session.idle()
        if pair:
            dfu_flash.verify_bootloader_compatible(session.read(0, dfu_flash.BASE), ref_bootloader)
            dfu_flash.require(session.read(pair.original.base, len(pair.original.padded)) == pair.original.padded,
                              '写入前屏幕资源已变化，未写入。')
        if _GUI is not None:
            session.write(on_progress=_on_flash_progress)
        else:
            session.write()
        _emit_progress('flash', 100.0, '写入与回读校验全部完成')
        outcome.reboot_triggered = True
        return outcome
    except BaseException as exc:
        erase_attempted = bool(session.gate.erase_attempted)
        verified = bool(session.gate.verified)
        manifest_attempted = bool(session.gate.manifest_attempted)

        if not erase_attempted:
            # No sector erase ever reached the USB backend: leave the device untouched, do NOT roll back.
            try:
                session.close()
                session_closed = True
            except Exception:  # noqa: BLE001
                pass
            raise

        if verified:
            # Full image already written and byte-for-byte readback verified; failure happened only during
            # post-verify idle() or DFU exit/manifestation. NEVER erase/rollback a verified flash image!
            outcome.reboot_triggered = manifest_attempted
            outcome.manifest_warning = str(exc)
            try:
                session.close()
                session_closed = True
            except Exception:  # noqa: BLE001
                pass
            if manifest_attempted:
                print(f'  提示：新固件已完成全量回读校验，退出 DFU 时 USB 返回：{exc}（通常为设备已开始重启，不执行回滚）。',
                      flush=True)
                return outcome
            raise RuntimeError(
                f'新固件已完整写入并通过逐字节回读校验，但在发送 DFU 退出指令前的状态查询失败（{exc}）。\n'
                '为保护已校验通过的镜像，未执行擦除或回滚；重新插拔键盘 USB 线即可启动新固件。'
            ) from exc

        print(f'\n  !!! 写入或回读校验失败（已触发擦除）：{exc}', flush=True)
        print('  正在尝试向同一台 DFU 设备写入已核验的原厂固件…', flush=True)
        restored = False

        # Step A: Prefer reusing the SAME already-open session handle without re-enumerating.
        try:
            session.gate = dfu_flash.Gate(restore_plan, extra_plans=rollback_ui)
            session.gate.descriptors_ok = True
            session.idle()
            cur_boot = session.read(0, dfu_flash.BASE)
            dfu_flash.verify_bootloader_compatible(cur_boot, ref_bootloader)
            session.write()
            outcome.reboot_triggered = True
            restored = True
            print('  已通过原会话自动恢复原厂固件并退出 DFU。', flush=True)
        except Exception as same_exc:  # noqa: BLE001
            if session.gate.verified:
                # Same-session rollback ALREADY wrote and byte-for-byte readback-verified stock_backup!
                # Do NOT reopen and erase/write stock a second time.
                outcome.reboot_triggered = bool(session.gate.manifest_attempted)
                restored = True
                print(f'  原会话回滚已完成原厂镜像全量回读校验（退出 DFU 时返回：{same_exc}，不再二次擦写）。',
                      flush=True)
            else:
                print(f'  原会话回滚未成功（{same_exc}），尝试重连并复核设备身份后恢复…', flush=True)
                try:
                    session.close()
                    session_closed = True
                except Exception:  # noqa: BLE001
                    pass

                # Step B: Reopen ONLY after verifying physical USB port topology AND compatible bootloader readback.
                time.sleep(0.5)
                try:
                    b2, d2 = find_dfu_device()
                    if d2 is None:
                        raise RuntimeError('未检测到 DFU 设备')
                    _check_dfu_identity(dev_ident, _dfu_identity(d2))
                    rs = _write_session(b2, d2, restore_plan, extra_plans=rollback_ui)
                    try:
                        rs.validate()
                        rs.idle()
                        reopened_boot = rs.read(0, dfu_flash.BASE)
                        dfu_flash.verify_bootloader_compatible(reopened_boot, ref_bootloader)
                        try:
                            rs.write()
                            outcome.reboot_triggered = True
                            restored = True
                            print('  已核验设备身份并自动恢复原厂固件、退出 DFU。', flush=True)
                        except Exception as rw_exc:  # noqa: BLE001
                            if rs.gate.verified:
                                outcome.reboot_triggered = bool(rs.gate.manifest_attempted)
                                restored = True
                                print(f'  重连回滚已完成原厂镜像全量回读校验（退出 DFU 时返回：{rw_exc}）。',
                                      flush=True)
                            else:
                                raise
                    finally:
                        rs.close()
                except Exception as rec_exc:  # noqa: BLE001
                    if pair:
                        raise RuntimeError(f'双区回滚未完成，请保持连接，禁止单独恢复 App。'
                                           f'原厂备份 {backup_dir}，资源快照 {pair.snapshot}。') from rec_exc
                    if backup_dir is None:
                        raise RuntimeError('官方基准恢复未完成，请保持连接，检查升级接口后再恢复官方基准。') from rec_exc
                    print(
                        f'  自动恢复已安全停止：{rec_exc}\n'
                        f'  您的原厂备份完整保存在：{backup_dir}\n'
                        f'  请保持键盘连接并手动执行：\n'
                        f'    {dfu_ops.restore_command(backup_dir)}',
                        flush=True,
                    )

        if restored:
            raise RuntimeError(f'写入新固件失败（{exc}），但已自动恢复原厂固件。') from exc
        raise
    finally:
        if not session_closed:
            try:
                session.close()
            except Exception:  # noqa: BLE001
                pass


def wait_for_reboot_silence(deadline: float, *, cancellable: bool = False) -> None:
    """Enforce the remaining 20 s HID silence window after any DFU manifestation/reboot."""
    rem = deadline - time.monotonic()
    if rem <= 0:
        return
    print(f'  等待屏幕重启静默期（还剩 {int(rem + 0.999)} 秒，请勿插拔键盘或发送 HID 指令）…', flush=True)
    step_s = 1.0 if _GUI is not None else 5.0
    while True:
        if cancellable:
            _check_cancelled()
        rem = deadline - time.monotonic()
        if rem <= 0:
            _emit_progress('boot', 100.0, '重启静默期结束，正在验收通信…')
            break
        left = int(rem + 0.999)
        pct = max(0.0, min(100.0, (BOOT_WAIT_S - rem) * 100.0 / BOOT_WAIT_S))
        _emit_progress('boot', pct, f'屏幕重启静默保护中，剩余 {left} 秒（请勿插拔键盘）…')
        time.sleep(min(step_s, rem))
        if _GUI is None:
            left_after = int(max(0.0, deadline - time.monotonic()) + 0.999)
            if left_after > 0:
                print(f'    剩余 {left_after} 秒…', flush=True)


def _matches_patch(info: dict, ep0_variant: str | None, min_patch_version: int = LATEST_PATCH_VERSION) -> bool:
    if not ep0_variant and min_patch_version in DISPLAY_RELEASES and min_patch_version != LATEST_PATCH_VERSION:
        return _supported_release(info) and info['patch_version'] == min_patch_version
    if not info.get('realtime') or (int(info.get('flags') or 0) & LATEST_FLAGS) != LATEST_FLAGS:
        return False
    version = int(info.get('patch_version') or 0)
    flags2 = int(info.get('flags2') or 0)
    if ep0_variant:
        # The V5 dual experiment shares V6 capabilities but has a different trial policy.
        return version == make_patch.EP0_PATCH_VERSION and flags2 == EP0_VARIANT_FLAGS[ep0_variant]
    if version < min_patch_version:
        return False
    if version < LATEST_PATCH_VERSION:
        # Only an explicit developer override permits a lower version, never a V5 experiment.
        return not (flags2 & EP0_FLAG_MASK)
    if version == LATEST_PATCH_VERSION:
        return flags2 == LATEST_FLAGS2
    # Leave a newer release installed if it adds capabilities compatible with this build.
    return (flags2 & (LATEST_FLAGS2 | EP0_FLAG_MASK)) == LATEST_FLAGS2


def wait_and_verify_boot(silence_deadline: float, expect_realtime: bool, backup_dir: Path,
                         *, min_patch_version: int = LATEST_PATCH_VERSION, ep0_variant: str | None = None) -> dict:
    """Wait out the 20 s HID silence deadline after DFU exit, then verify screen version & HELLO."""
    wait_for_reboot_silence(silence_deadline)
    info = None
    last_err = None
    for _ in range(10):
        try:
            info = probe_hid_screen()
            if info is not None:
                break
        except Exception as exc:  # noqa: BLE001
            last_err = type(exc).__name__  # keep OS paths and USB instance IDs out of the terminal event
        time.sleep(1.0)
    if info is None:
        detail = f'（最后错误：{last_err}）' if last_err else ''
        _require_no_dfu()
        raise RuntimeError(f'重启后未检测到屏幕 HID（5542:0001）{detail}。请检查 USB 连接。' + DFU_WAIT_HINT)
    if expect_realtime:
        if not _matches_patch(info, ep0_variant, min_patch_version):
            _record_reply('hello_mismatch', info)
            if ep0_variant:
                expected = f'EP0 实验版 patch_version = {make_patch.EP0_PATCH_VERSION}, flags2 = 0x{EP0_VARIANT_FLAGS[ep0_variant]:X}'
            elif profile := DISPLAY_RELEASES.get(min_patch_version):
                expected = f'V{min_patch_version} 正式版，flags = {profile.flags}，flags2 = 0x{profile.flags2:X}'
            else:
                expected = f'补丁版本至少为 V{min_patch_version}'
            raise RuntimeError(f'重启后实时协议验收未通过（期望 {expected}）。' + DFU_WAIT_HINT)
    else:
        if info['realtime']:
            raise RuntimeError('恢复原厂后仍检测到实时协议，请检查屏幕状态。')
    return info


def observe_release_startup(first: dict, expected_build: str, *, cancellable: bool = False) -> None:
    """Keep the service paused across the first trial window. Never reflash on a lost reply."""
    if first['build'].split() != expected_build.split() or not first.get('path'):
        raise RuntimeError('启动后的屏幕接口或官方构建与写入目标不符，无法完成验收。' + DFU_WAIT_HINT)
    print(f'  首次通信正常，保持屏幕服务暂停 {RELEASE_OBSERVE_S} 秒后再次核对启动状态，请勿拔插…', flush=True)
    deadline = time.monotonic() + RELEASE_OBSERVE_S
    # Enumerate only. Do not start a stream that could overlap the stock
    # trial-confirmation routine, or probe a replacement device after disconnect.
    while (remaining := deadline - time.monotonic()) > 0:
        if cancellable:
            _check_cancelled()
        _emit_progress('trial', 100 * (1 - remaining / RELEASE_OBSERVE_S),
                       f'正在等待屏幕稳定运行，还需约 {int(remaining + 0.999)} 秒，请勿拔插…')
        time.sleep(min(1.0, remaining))
        if unique_screen_path() != first['path']:
            _require_no_dfu()
            raise RuntimeError('试运行期间屏幕断开或接口发生变化，未完成启动验收。' + DFU_WAIT_HINT)
    _require_no_dfu()
    if cancellable:
        _check_cancelled()
    try:
        final = probe_hid_screen()
    except Exception as exc:
        raise RuntimeError('屏幕试运行后通信失败。' + DFU_WAIT_HINT) from exc
    if first != final:
        _record_reply('trial_mismatch', final)
        raise RuntimeError('屏幕试运行前后的接口、版本或能力应答不一致，未完成启动验收。' + DFU_WAIT_HINT)
    _require_no_dfu()
    _emit_progress('trial', 100, '屏幕启动通信复验通过。')


def wait_for_normal_hid(*, cancellable: bool = False, rescue_dfu: bool = False):
    """Observe enumeration only. Never open DFU or send a report to make it leave."""
    deadline = time.monotonic() + RECONNECT_WAIT_S
    previous = None
    while True:
        if cancellable:
            _check_cancelled()
        _, dfu, problem = probe_dfu()
        path = unique_screen_path()
        interfaces = (path is not None, dfu is not None or problem is not None)
        if rescue_dfu and not interfaces[1]:
            rescue_dfu = False  # A later DFU enumeration could be a different device.
        if previous != interfaces:
            _checkpoint('enumeration', state='hid' if interfaces[0] else 'absent', dfu_present=interfaces[1])
            previous = interfaces
        if path is not None:
            if dfu is not None or problem is not None:
                raise DisplayUnverified('同时检测到屏幕和升级接口，请只连接一把键盘，待状态稳定后再验证。')
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if rescue_dfu and interfaces == (False, True):
                return None  # Still in DFU. Only the normal verified restore path may proceed.
            raise DisplayUnverified('未等到屏幕恢复正常接口，请保持供电并检查连接。本次没有重新刷写。')
        _emit_progress('reconnect', 100 * (1 - remaining / RECONNECT_WAIT_S),
                       f'等待屏幕自行启动，最多还需 {int(remaining + 0.999)} 秒，请保持连接。')
        time.sleep(min(1.0, remaining))

    _emit_progress('reconnect', 100, '已发现正常屏幕接口。')
    deadline = time.monotonic() + BOOT_WAIT_S
    try:
        while (remaining := deadline - time.monotonic()) > 0:
            if cancellable:
                _check_cancelled()
            _emit_progress('boot', 100 * (1 - remaining / BOOT_WAIT_S),
                           f'等待屏幕完成开机，还需约 {int(remaining + 0.999)} 秒。')
            time.sleep(min(1.0, remaining))
            if unique_screen_path() != path:
                raise DisplayUnverified('屏幕在启动期间断开或发生变化。' + DFU_WAIT_HINT)
        _require_no_dfu()
    except BaseException:
        dfu_ops.record_reboot_silence(BOOT_WAIT_S)
        raise
    _emit_progress('boot', 100, '准备检查屏幕固件。')
    return path


def rescue_connection(expect_dfu: bool) -> dict | None:
    """Never enter DFU to diagnose a normal screen. Only persistent DFU can need a restore."""
    step(2, 5, '检查屏幕驱动与启动状态')
    _, dev, problem = probe_dfu()
    in_dfu = dev is not None or problem is not None
    mismatch = screen_driver_mismatch()
    if in_dfu and (not expect_dfu or mismatch or unique_screen_path() is not None):
        raise RuntimeError('屏幕接口状态不一致，请只连接一把键盘，重新检查后再试。')
    if mismatch:
        _bind_driver('hid')
    elif not in_dfu and unique_screen_path() is None:
        raise RuntimeError('未检测到屏幕。请用 USB 数据线直连键盘，切到有线模式后重试。')
    path = wait_for_normal_hid(cancellable=True, rescue_dfu=in_dfu)
    if path is None:
        if not in_dfu:
            raise RuntimeError('正常屏幕连接已变化，已停止救砖。')
        return None
    _check_cancelled()
    info = probe_hid_screen()
    if not info or info.get('path') != path or info.get('model') != SCREEN_MODEL:
        raise DisplayUnverified('屏幕未正常应答或型号不匹配，本次未写入固件。')
    _require_no_dfu()
    _record_reply('before', info)
    return info


def _supports_build(version: int, build: str) -> bool:
    return any(build.split() == t.build_string.split() for t in make_patch.release_targets(version))


def _supported_release(info: dict) -> bool:
    version = info.get('patch_version')
    profile = DISPLAY_RELEASES.get(version)
    return (profile is not None and info.get('realtime') is True and info.get('proto_version') == 2
            and info.get('flags') == profile.flags and info.get('flags2') == profile.flags2
            and _supports_build(version, info.get('build') or ''))


def verify_release_boot(expected_build: str | None = None, expected_version: int | None = None,
                        *, first: dict | None = None, verify_only: bool = False) -> dict:
    """Use the existing post-flash HELLO or wait for a read-only recovery before the first HELLO."""
    if first is None:
        path = wait_for_normal_hid(cancellable=verify_only)
        if verify_only:
            _check_cancelled()
            step(3, 4, '核验正式版固件与启动状态')
        first = probe_hid_screen()
        if not first or first.get('path') != path:
            raise DisplayUnverified('屏幕未正常应答或接口发生变化。' + DFU_WAIT_HINT)
    if not _supported_release(first) or (expected_version is not None and first['patch_version'] != expected_version):
        _record_reply('hello_mismatch', first)
        raise DisplayUnverified('未识别到与当前底包匹配的正式版，请检查屏幕固件版本。')
    _record_reply('hello', first)
    observe_release_startup(first, expected_build or first['build'], cancellable=verify_only)
    _checkpoint('startup_checked', build=first['build'], version=first['patch_version'])
    return first


def verify_service_display(client, previous_session: str | None, info: dict, *, cancellable: bool = False) -> dict:
    """Start exactly once after lock release. Only the service owns HID from here on."""
    if client is None:
        raise DisplayUnverified('未找到本机屏幕服务，请启动桌面软件后再验证显示。')

    def status():
        try:
            result = client.get('/api/status', timeout=2.0)
        except Exception:
            raise DisplayUnverified('无法读取屏幕服务状态，请检查桌面软件是否正在运行。') from None
        device = result.get('device') or {}
        if (result.get('service') or {}).get('fake') or device.get('fake'):
            raise DisplayUnverified('模拟设备无法验证真机显示。')
        return device, result.get('runner') or {}

    before, runner = status()
    if runner.get('state') not in ('stopped', 'error') or before.get('state') not in ('idle', 'disconnected'):
        raise DisplayUnverified('屏幕服务状态已变化，未重复启动显示，请重新验证。')
    if cancellable:
        _check_cancelled()
    _emit_progress('display', 0, '正在启动当前页面。')
    try:
        client.post('/api/runner/start', timeout=3.0)
    except Exception:
        raise DisplayUnverified('无法确认显示服务已启动，请检查桌面软件的运行状态。') from None

    deadline = time.monotonic() + SERVICE_CONNECT_S
    session = observed_at = None
    dual_required = None
    last_confirmed = last_dual = 0
    while True:
        if cancellable:
            _check_cancelled()
        device, runner = status()
        now = time.monotonic()
        active = runner.get('state')
        code = runner.get('error_code') or device.get('error_code')
        if active in ('stopping', 'stopped', 'error') or device.get('state') in ('error', 'absent'):
            raise DisplayUnverified('显示服务已停止或屏幕已断开，未能确认显示。请保持供电并检查运行日志。')
        if session is None and device.get('state') != 'connected':
            if code not in (None, 'SCREEN_BOOTING') or now >= deadline:
                raise DisplayUnverified('显示服务未能连接屏幕，请保持供电并检查连接。')
            _emit_progress('display', 5, '正在等待显示服务连接屏幕。')
        else:
            sid = device.get('session_id')
            if device.get('state') != 'connected' or not isinstance(sid, str) or not sid or (
                    sid in (previous_session, before.get('session_id')) or (session is not None and sid != session)):
                raise DisplayUnverified('显示连接已中断、重建或无法确认新会话，请检查屏幕状态。')
            if session is None:
                session, deadline = sid, now + FIRST_FRAME_S
            caps = device.get('capabilities') or {}
            if ((device.get('build') or '').split() != info['build'].split()
                    or any(caps.get(k) != info[k] for k in ('patch_version', 'flags', 'flags2', 'proto_version'))):
                raise DisplayUnverified('显示服务连接的屏幕固件与刚才验收的版本不一致。')
            trace = device.get('display_trace') or {}
            dual = device.get('dual_hid') or {}
            if (code or runner.get('error') or device.get('error') or trace.get('first_error') or dual.get('error')
                    or active not in ('starting', 'running') or (observed_at is not None and active != 'running')):
                raise DisplayUnverified('页面显示期间发生错误，未能验证持续显示。请检查屏幕服务日志。')
            confirmed, dual_ok = trace.get('confirmed', 0), trace.get('dual_confirmed', 0)
            if (type(confirmed) is not int or type(dual_ok) is not int or confirmed < last_confirmed
                    or dual_ok < last_dual or dual_ok > confirmed):
                raise DisplayUnverified('屏幕确认计数异常，无法验证显示。')
            last_confirmed, last_dual = confirmed, dual_ok
            dual_active = dual.get('active')
            if (not isinstance(dual_active, bool) or (dual_required is not None and dual_active != dual_required)
                    or (not DISPLAY_RELEASES[info['patch_version']].flags2 & 0x400 and (dual_active or dual_ok))):
                raise DisplayUnverified('显示通道发生变化，未能验证稳定显示。')
            dual_required = dual_active
            if active == 'running' and confirmed and (not dual_required or dual_ok):
                if observed_at is None:
                    observed_at = now
                    # Retain only the service's random public correlation ID and
                    # numeric frame latency, never arbitrary service payloads.
                    public_id = sid if re.fullmatch(r'[0-9a-f]{16}', sid) else None
                    latency = trace.get('first_ms')
                    first_ms = latency if type(latency) is int and latency >= 0 else None
                    _checkpoint('first_frame', session_id=public_id, confirmed=confirmed, dual_confirmed=dual_ok,
                                first_ms=first_ms, dual_active=dual_required)
                elapsed = now - observed_at
                if elapsed >= DISPLAY_OBSERVE_S:
                    _emit_progress('display', 100, '屏幕已确认前台画面，持续显示验证通过。')
                    return dict(confirmed=confirmed, dual_confirmed=dual_ok, dual_active=dual_required,
                                session_id=public_id, observed_s=int(elapsed), first_ms=first_ms)
                _emit_progress('display', 50 + elapsed * 50 / DISPLAY_OBSERVE_S,
                               f'屏幕已确认画面，继续观察约 {int(DISPLAY_OBSERVE_S - elapsed + 0.999)} 秒。')
            elif now >= deadline:
                raise DisplayUnverified('尚未收到前台画面确认。请启用自定义页面并将屏幕切到该页，再验证显示。')
            else:
                _emit_progress('display', 20, '等待屏幕确认第一张画面，请将屏幕切到自定义页面。')
        time.sleep(0.5)


def _build_ep0(stock: bytes, target: make_patch.Target, outdir: Path, variant: str = 'ep0') -> tuple[bytes, dict]:
    """Pin the experimental build separately and prove that the exact original can be recovered."""
    expected = make_patch.ep0_fingerprint(stock, variant)
    image, meta = make_patch.build(stock, variant, outdir)
    dfu_flash.require((len(image), digest(image)) == expected, 'EP0 实验固件长度或 SHA-256 与登记值不符')
    snapshot = image.ljust(make_patch.APP_SIZE, b'\xff')
    dfu_flash.require(make_patch.ep0_variant(snapshot, target) == variant
                      and make_patch.unpatch_to_stock(snapshot) == (target, stock, 'patched'),
                      'EP0 实验固件无法逐字节还原当前原厂基线')
    return image, meta


def _prebuilt_for(version: int) -> bool:
    return make_patch.prebuilt_ready(version=version) if version != LATEST_PATCH_VERSION else make_patch.prebuilt_ready()


def _build_release(stock: bytes, target: make_patch.Target, outdir: Path, *,
                   use_prebuilt: bool, allow_unapproved: bool, version: int = LATEST_PATCH_VERSION) -> tuple[bytes, dict]:
    """Pin to this exact padded stock, including the presence or absence of its DFU suffix."""
    dfu_flash.require(version in make_patch.RELEASE_VERSIONS, '不支持此正式版补丁')
    if version != LATEST_PATCH_VERSION:
        dfu_flash.require(not allow_unapproved, f'V{version} 只能使用已登记的正式版')
    if use_prebuilt:
        image, meta = (make_patch.apply_prebuilt(stock, outdir, version=version)
                       if version != LATEST_PATCH_VERSION else make_patch.apply_prebuilt(stock, outdir))
    else:
        image, meta = make_patch.build(stock, make_patch.RELEASE_VARIANTS[version], outdir)
    if not allow_unapproved:
        expected = make_patch.approved_sha(target, stock, version=version)
        actual = digest(image)
        dfu_flash.require(actual == expected,
                          f'生成补丁产物 SHA-256（{actual}）与 {target.name} 的已验收发布摘要（{expected}）不一致，已拒绝刷写。\n'
                          '请检查安装文件完整性或仓库源码与 Arm GNU 14.3.Rel1 工具链。')
        snapshot = image.ljust(make_patch.APP_SIZE, b'\xff')
        dfu_flash.require(make_patch.unpatch_to_stock(snapshot) == (target, stock, 'patched'),
                          '正式固件无法逐字节还原当前原厂基线')
    return image, meta


def run_dry(input_path: Path | None, backup_dir: Path, restore: bool,
            *, restore_source: str = 'auto', allow_unapproved: bool = False,
            ui_image_path: Path | None = None, ep0_variant: str | None = None,
            release_version: int = LATEST_PATCH_VERSION) -> int:
    src = input_path or (backup_dir / 'app_8000_7F000.bin')
    if not src.is_file():
        raise FileNotFoundError(f'未找到固件备份文件：{src}')
    data = src.read_bytes()
    if restore:
        if restore_source == 'baseline':
            return _dry_baseline(data, ui_image_path)
        if restore_source == 'backup':
            try:
                target, device = make_patch.check_input(data)
                stock, state = device, 'stock'
            except ValueError:
                t_any, _, padded_any, _, _ = verify_backup_dir_any(src.parent, allow_custom_stock=True)
                target, device, stock, state = t_any, padded_any, padded_any, 'stock'
        else:
            device = data
            trimmed_ep0 = None
            if len(device) != make_patch.APP_SIZE:
                # Offline files may be a registered, trimmed build artifact or a known raw stock DFU.
                fingerprint = (len(data), digest(data))
                padded = data.ljust(make_patch.APP_SIZE, b'\xff')
                trimmed_ep0 = next((v for t in make_patch.TARGETS if (v := make_patch.ep0_variant(padded, t))), None)
                if trimmed_ep0 or any(fingerprint in t.known_patch_images for t in make_patch.TARGETS):
                    device = padded
                else:
                    _, device = make_patch.check_input(data)
            target, stock, state = make_patch.unpatch_to_stock(device)
            if trimmed_ep0:
                dfu_flash.require(fingerprint == make_patch.ep0_fingerprint(stock, trimmed_ep0), 'EP0 实验固件裁剪长度或摘要不符')
        plan = dfu_flash.Plan(_build_restore_image(stock, device, target))
        stock_sha = digest(stock)
        print(json.dumps({'mode': 'restore', 'target': target.name if target is not None else 'custom_stock',
                          'device_state': state, 'sha256': stock_sha, 'stock_sha256': stock_sha,
                          'write_sha256': plan.sha256, 'sectors': len(plan.sectors)}, ensure_ascii=False, indent=2))
        return 0
    target, padded = make_patch.check_input(data)
    print(f'识别到受支持的原厂固件：{target.name}（{target.build_string}）')
    outdir = (REPO / 'firmware' / 'build' / 'auto_dryrun' / target.name).resolve()
    if ep0_variant:
        image, meta = _build_ep0(padded, target, outdir, ep0_variant)
        approved = make_patch.ep0_fingerprint(padded, ep0_variant)[1]
    else:
        image, meta = _build_release(padded, target, outdir,
                                     use_prebuilt=not allow_unapproved and _prebuilt_for(release_version),
                                     allow_unapproved=allow_unapproved, version=release_version)
        approved = make_patch.approved_sha(target, padded, version=release_version)
    actual_sha = digest(image)
    plan = dfu_flash.Plan(image)
    summary: dict[str, object] = {
        'mode': 'patch',
        'target': target.name,
        'build_string': target.build_string,
        'patch_version': meta['patch_version'],
        'variant': meta['variant'],
        'experimental': ep0_variant is not None,
        'flags': DISPLAY_RELEASES[release_version].flags,
        'flags2': EP0_VARIANT_FLAGS[ep0_variant] if ep0_variant else DISPLAY_RELEASES[release_version].flags2,
        'patched_sha256': actual_sha,
        'approved_sha256': approved,
        'patched_bytes': len(image),
        'erase_write_sectors': len(plan.sectors),
        'range': f'0x{plan.sectors[0]:05X}..0x{plan.end - 1:05X}',
    }
    if ui_image_path is not None:
        ui_plan, ui_reason = resolve_external_ui_plan(target, ui_image_path=ui_image_path, allow_cdn=False)
        if ui_plan is not None:
            summary['ui_pack'] = {
                'name': target.ui_pack,
                'source': ui_reason,
                'banner': ui_plan.banner,
                'sha256': ui_plan.sha256,
                'bytes': len(ui_plan.image),
                'erase_write_sectors': len(ui_plan.sectors),
                'range': f'0x{ui_plan.sectors[0]:08X}..0x{ui_plan.end - 1:08X}',
            }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def confirm_before_write(prompt: str, assume_yes: bool, details: dict | None = None) -> bool:
    if assume_yes:
        return True
    if _GUI is not None:
        action = _GUI.prompt(
            'confirm_write',
            '写入前最终安全确认',
            prompt,
            details=details or {},
        )
        # Strictly accept only explicit `confirm` for destructive erase/write operations.
        return action == 'confirm'
    ans = input(f'  {prompt}输入 y 并回车继续（其他键取消，不擦写设备）：').strip().lower()
    return ans == 'y'


def main(argv: list[str] | None = None) -> int:
    global _GUI
    ap = argparse.ArgumentParser(description=f'AULA Neos75 屏幕固件安全刷写工具，默认安装 V{LATEST_PATCH_VERSION} 双通道 HID 正式版')
    ap.add_argument('--restore', action='store_true', help='从已校验的备份或设备闪存无损恢复原厂屏幕固件')
    ap.add_argument('--return-beta-v6', type=Path, metavar='PRE',
                    help='真机测试后配合 --restore 和内测原厂 --backup，从原机双区快照恢复内测版 V6')
    ap.add_argument('--restore-source', choices=('auto', 'backup', 'unpatch', 'baseline', 'public-pair'), default='auto',
                    help='恢复来源：自动、本机备份、闪存重建、同代官方基准，或真机测试专用的 420+419 双区切换')
    ep0 = ap.add_mutually_exclusive_group()
    ep0.add_argument('--ep0-bench', action='store_const', const='ep0', dest='ep0_variant',
                     help='实验性 HID EP0 Output 测速固件，测速成功后才可确认试运行')
    ep0.add_argument('--ep0-lab', action='store_const', const='lab', dest='ep0_variant',
                     help='实验性 HID EP0 Lab 固件，额外声明 1024 字节的 Feature 报告')
    ep0.add_argument('--ep0-wide', action='store_const', const='wide', dest='ep0_variant',
                     help='实验性 HID EP0 Wide 固件，额外声明 2048 字节的 Feature 报告')
    ep0.add_argument('--ep0-bulk', action='store_const', const='bulk', dest='ep0_variant',
                     help='实验性 HID + USB Bulk 复合设备固件，须通过 Bulk 测速才可确认试运行')
    ep0.add_argument('--dual-hid', action='store_const', const='dual', dest='ep0_variant',
                     help='指定旧版 V5 双通道 HID 实验固件。安装最新双通道正式版请省略此选项')
    ap.add_argument('--dry-run', action='store_true', help='离线干跑：自动识别固件并试编译，不访问 USB 设备')
    ap.add_argument('--probe-json', action='store_true', help='快速只读探测本机备份、编译工具链与 DFU 状态（JSON）')
    ap.add_argument('--gui-json', action='store_true', help='桌面端结构化 JSON 事件流交互模式')
    ap.add_argument('--release-version', type=int, choices=make_patch.RELEASE_VERSIONS,
                    help='指定当前原厂底包对应的正式版本，配合 --force 可重装同一版')
    ap.add_argument('--verify-display', action='store_true',
                    help='等待屏幕自行启动并通过本机服务验证当前页面，不进入 DFU 或写入固件')
    ap.add_argument('--rescue', action='store_true', help='先修复驱动并等待正常启动，仅对持续停在升级模式的屏幕尝试恢复')
    ap.add_argument('--expect-dfu', action='store_true', help='仅继续已有 DFU 会话，若屏幕已启动则停止，不再主动进入 DFU')
    ap.add_argument('--input', type=Path, help='配合 --dry-run 指定测试用的固件文件')
    ap.add_argument('--ui-image', type=Path, help='配合 --dry-run 验证配套的外部屏幕 UI 资源包（0x70080000）')
    ap.add_argument('--backup', type=Path, default=DEFAULT_BACKUP_DIR,
                    help=f'原厂备份目录（默认 {DEFAULT_BACKUP_DIR}）')
    ap.add_argument('--force', action='store_true', help='即使屏幕已运行目标补丁（或已是原厂）也重新刷写')
    ap.add_argument('--yes', '-y', action='store_true', help='跳过交互确认提示')
    ap.add_argument('--allow-unapproved-build', action='store_true',
                    help='（仅开发者）允许写入 SHA-256 不同于内置已验收发布摘要的自编译补丁')
    ap.add_argument('--allow-unregistered-patch', action='store_true',
                    help='（仅开发者）允许从不在已知摘要列表中的自编译补丁原地升级')
    ap.add_argument('--allow-unknown-bootloader', action='store_true',
                    help='（仅开发者）允许未知稳定指纹的新批次 Bootloader')
    args = ap.parse_args(argv)
    if args.rescue and (not args.restore or args.restore_source != 'auto' or args.return_beta_v6
                        or args.force or args.yes or args.probe_json or args.dry_run or args.allow_unknown_bootloader
                        or args.allow_unregistered_patch or args.allow_unapproved_build or args.backup != DEFAULT_BACKUP_DIR):
        ap.error('--rescue 只能配合 --restore 自动核验，不能强制刷写、指定备份或跳过确认。')
    public_pair = args.restore_source == 'public-pair'
    beta_snapshot = args.return_beta_v6
    if beta_snapshot and (not args.restore or args.restore_source != 'auto'):
        ap.error('--return-beta-v6 仅能与 --restore 配合使用，不可指定其他恢复来源。')
    switching = public_pair or beta_snapshot is not None
    if switching and (args.gui_json or args.expect_dfu or args.dry_run):
        ap.error('双区切换仅支持从正常运行的屏幕发起的交互式真机测试。')
    baseline = args.restore_source == 'baseline' or switching
    if baseline and (args.probe_json or args.yes or args.force or args.allow_unknown_bootloader
                     or args.allow_unapproved_build or args.allow_unregistered_patch):
        ap.error('官方基准恢复必须核对设备并确认写入，不能与跳过确认、强制覆盖或开发选项组合。')
    if args.release_version is not None and (
            args.restore or args.verify_display or args.ep0_variant or args.probe_json or args.ui_image is not None
            or args.allow_unapproved_build or args.allow_unregistered_patch or args.allow_unknown_bootloader):
        ap.error('--release-version 仅可用于正式补丁安装或离线验证，不能与恢复、实验版或开发选项组合。')
    if args.verify_display and (args.restore or args.ep0_variant or args.dry_run or args.probe_json or args.expect_dfu
                                or args.force or args.yes or args.allow_unapproved_build
                                or args.allow_unregistered_patch or args.allow_unknown_bootloader):
        ap.error('--verify-display 仅验证当前显示，不能与刷写、恢复、探测或开发选项组合。')
    if args.ep0_variant and (args.restore or args.gui_json or args.probe_json or args.ui_image is not None
                             or args.allow_unapproved_build or args.allow_unregistered_patch or args.allow_unknown_bootloader):
        ap.error('EP0 实验固件仅支持命令行刷写或离线干跑，不能与恢复、GUI、探测、UI 资源包或 --allow-* 组合。')
    if args.expect_dfu and args.force and args.release_version is None:
        ap.error('继续升级模式时强制重装需要明确指定正式版本。')
    if args.release_version is not None and args.gui_json and args.yes:
        ap.error('手动选版必须在桌面端确认写入。')
    if not args.restore and args.restore_source != 'auto':
        ap.error('--restore-source 仅可配合 --restore 使用。')
    if args.input is not None and not args.dry_run:
        ap.error('--input 仅可配合 --dry-run 使用；真机刷写始终从键盘闪存直接读取并识别。')
    if args.ui_image is not None and not args.dry_run:
        ap.error('--ui-image 当前仅配合 --dry-run 验证使用；真机联动刷写将在官方正式 CDN 公布后启用。')
    args.backup = args.backup.expanduser().resolve()

    if sys.stdout is not None and hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')

    if args.probe_json:
        return run_probe_json(args.backup)

    orig_stdout = sys.stdout
    gui_bridge: GuiBridge | None = None
    if args.gui_json:
        gui_bridge = GuiBridge(orig_stdout, sys.stdin)
        _GUI = gui_bridge
        sys.stdout = _LogCaptureStream(gui_bridge.emit)

    active_backup_dir = args.backup
    try:
        print('=== AULA Neos75 屏幕固件一键刷写工具（支持出厂版、官方云端版与 2026-11 内测版）===', flush=True)
        release_version = args.release_version or LATEST_PATCH_VERSION
        patch_version = make_patch.EP0_PATCH_VERSION if args.ep0_variant else release_version
        manual = args.release_version is not None
        profile = DISPLAY_RELEASES[release_version]
        release_label = '双通道 HID 正式版' if profile.flags2 & 0x400 else '单通道 HID 正式版'
        if args.verify_display:
            print('  仅验证已安装固件和当前页面，不进入升级模式，不写入固件。', flush=True)
        elif args.ep0_variant:
            print(f'  已选择旧版 V{patch_version} 实验固件，仅使用当前原厂基线。{_trial_notice(args.ep0_variant)}', flush=True)
            if args.ep0_variant == 'bulk':
                print('  屏幕将重新枚举为 HID + USB Bulk 复合设备，VID/PID 仍为 5542:0001，应用态 USB 序列号增加 B 后缀。', flush=True)
            if args.ep0_variant in EP0_FEATURE_BYTES:
                feature_bytes = EP0_FEATURE_BYTES[args.ep0_variant]
                label = '双通道 HID' if args.ep0_variant == 'dual' else args.ep0_variant.title()
                print(f'  {label} 版会在 HID 报告描述符中新增 {feature_bytes} 字节的 Feature 报告。', flush=True)
        elif manual:
            print(f'  已指定 V{release_version} {release_label}，保持当前官方底包及原有 DFU 后缀状态。', flush=True)
        elif public_pair:
            print('  真机测试：将 11 月内测版屏幕程序和外部资源一起切换至官方公开版 420 + 419。', flush=True)
        elif beta_snapshot:
            print('  真机测试：恢复原机 11 月内测底包的正式 V6 及配套外部资源。', flush=True)
            public_ui, _ = resolve_external_ui_plan(make_patch.target_by_name(OFFICIAL_CLOUD_STOCK_TARGET))
            beta_image, beta_ui = _load_beta_v6(beta_snapshot, args.backup, public_ui)
        elif baseline:
            print('  恢复官方基准。只写屏幕 App 区，保留引导程序、配置及外部资源。', flush=True)
        elif not args.restore:
            print(f'  默认安装 V{patch_version} 双通道 HID 正式版，支持 64 字节 Output 和 2048 字节 Feature 报告。', flush=True)
        if args.dry_run:
            return run_dry(args.input, args.backup, args.restore, restore_source=args.restore_source,
                           allow_unapproved=args.allow_unapproved_build, ui_image_path=args.ui_image,
                           ep0_variant=args.ep0_variant, release_version=release_version)

        total_steps = 4 if args.verify_display else 5 if args.restore else 6
        needs_engine = not (args.restore or args.verify_display)
        use_prebuilt = needs_engine and not (args.ep0_variant or args.allow_unapproved_build) and _prebuilt_for(release_version)
        step1_title = (
            '检查桌面服务与冲突程序' if not needs_engine
            else ('检查桌面服务、冲突程序与内置补丁' if use_prebuilt else '检查桌面服务、冲突程序与编译工具链')
        )
        step(1, total_steps, step1_title)
        # Prepare/check patch engine (prebuilt runtime or Arm GCC) BEFORE touching USB/HID so we never enter DFU and fail later.
        if needs_engine:
            if use_prebuilt:
                print('  已检测到内置预编译固件补丁（免下载编译工具链）。', flush=True)
            elif _GUI is not None:
                ensure_toolchain_ready()
            else:
                make_patch.compiler()

        ensure_aula_hub_closed()
        _check_cancelled()
        flash_lock = dfu_ops.FlashMutex().acquire()
        reboot_silence_until = 0.0
        svc_client, prior_runner, previous_session = None, None, None
        # Only a verified normal boot can restart rendering. In particular,
        # a read-only DFU result or rollback is not a successful boot check.
        resume_allowed = False

        def finish_release(mode: str, info: dict, summary: str, **details) -> int:
            """Hand ownership to the service once. Never resume again in finally."""
            nonlocal flash_lock
            flash_lock.release()
            flash_lock = None
            display = None
            if args.verify_display or prior_runner:
                step(total_steps, total_steps, '确认屏幕实际显示当前页面')
                display = verify_service_display(svc_client, previous_session, info, cancellable=args.verify_display)
                summary += '屏幕已确认前台画面，持续显示验证通过。'
            else:
                summary += '显示服务原本未启动，尚未验证画面。可选择“验证显示”或使用 --verify-display。'
            print(f'  {summary}', flush=True)
            if _GUI is not None:
                _GUI.done(mode, summary, info=info, display_verified=display is not None, display=display, **details)
            return 0

        try:
            svc_client, prior_runner, previous_session = pause_service()
            if args.verify_display and svc_client is None:
                raise DisplayUnverified('未找到本机屏幕服务，请启动桌面软件后再验证显示。')
            remaining = dfu_ops.remaining_reboot_silence()
            if remaining:
                wait_for_reboot_silence(time.monotonic() + remaining, cancellable=args.verify_display)
            _check_cancelled()
            if args.rescue:
                recovered = rescue_connection(args.expect_dfu)
                if recovered is not None:
                    summary = '屏幕已恢复通信，本次未写入固件。'
                    if recovered['realtime'] and _supported_release(recovered):
                        verify_release_boot(first=recovered, verify_only=True)
                        if prior_runner:
                            return finish_release('verify', recovered, summary)
                        summary += '启动验证通过，显示服务保持停止。'
                    resume_allowed = True
                    print(summary, flush=True)
                    if _GUI is not None:
                        _GUI.done('connected', summary, info=recovered)
                    return 0
                _check_cancelled()
            if driver := screen_driver_mismatch():
                raise RuntimeError(f'正常屏幕 5542:0001 使用了 {driver}。请先在「屏幕固件」点击「一键救砖」恢复驱动。'
                                   '切勿替换键盘驱动。')
            if args.verify_display:
                step(2, total_steps, '等待屏幕自行启动')
                info = verify_release_boot(verify_only=True)
                return finish_release('verify', info, f"V{info['patch_version']} 正式版启动验证通过。")
            step(2, total_steps, '探测键盘屏幕状态（HID / DFU）')
            _, dfu_dev, dfu_problem = probe_dfu()
            _checkpoint('probe', dfu_present=dfu_dev is not None or dfu_problem is not None)
            hid_was_realtime = False
            public_stock = None
            pair = None
            if switching and (dfu_dev is not None or dfu_problem is not None):
                raise RuntimeError('切换双区前必须先核对正常启动的屏幕，未写入。')
            hid_info: dict | None = None
            hid_stock_info: dict | None = None
            if dfu_dev is None and dfu_problem is None:
                if args.expect_dfu or args.rescue:
                    raise RuntimeError('屏幕已离开升级模式，本次未写入。请保持供电，等待正常显示后重新检查状态。')
                waiting_path = None
                # A manual install is also available from a stopped/unstable
                # session. There is no previous live connection proving uptime.
                idle_install = (manual or args.restore) and svc_client is not None and prior_runner is None
                if idle_install and unique_screen_path() is None:
                    raise RuntimeError('未找到正常屏幕接口或升级接口，请保持连接后重新检查状态。')
                if (prior_runner == 'waiting' or idle_install) and not args.ep0_variant:
                    waiting_path = wait_for_normal_hid(cancellable=True)
                try:
                    hid_info = probe_hid_screen()
                except Exception as exc:  # noqa: BLE001
                    raise RuntimeError(f'读取屏幕 HID 状态失败（通信超时或异常，无法判断当前固件状态）：{exc}') from exc
                if hid_info is None:
                    raise RuntimeError('未检测到 Neos75 键盘屏幕（HID 5542:0001 或 DFU 5542:1000）。请确认键盘通过 USB 有线连接电脑。')
                if waiting_path is not None and hid_info.get('path') != waiting_path:
                    raise DisplayUnverified('屏幕接口发生变化，已停止操作，请重新检查。')
                _require_no_dfu()
                hid_was_realtime = bool(hid_info.get('realtime'))
                _record_reply('before', hid_info)
                if not hid_was_realtime:
                    hid_stock_info = hid_info
                print(f"  屏幕型号：{hid_info['model']}  当前构建：{hid_info['build']}", flush=True)
                if baseline:
                    # Download before sending the DFU entry command whenever HID is available.
                    resume_allowed = prior_runner == 'running'
                    dfu_flash.require(hid_info.get('model') == SCREEN_MODEL, '屏幕型号与官方基准不匹配，未写入。')
                    current = _target_for_build(hid_info['build'])
                    if public_pair:
                        dfu_flash.require(current.name == 'beta_20261111_0021',
                                          '双区切换仅支持已适配的 11 月内测版，未写入。')
                        public_stock = _public_baseline()
                        public_ui, _ = resolve_external_ui_plan(make_patch.target_by_name(OFFICIAL_CLOUD_STOCK_TARGET))
                        dfu_flash.require(public_ui is not None, '缺少配套的公开版资源，未写入。')
                    elif beta_snapshot:
                        dfu_flash.require(current.name == OFFICIAL_CLOUD_STOCK_TARGET and _supported_release(hid_info)
                                          and hid_info['patch_version'] == 6, '需从公开版 420 的正式 V6 切回，未写入。')
                        public_stock = _public_baseline()
                    elif _baseline_target(current.paired_ui_pack()).name == OFFICIAL_CLOUD_STOCK_TARGET:
                        public_stock = _public_baseline()
                    _check_cancelled()
                    resume_allowed = False
                if manual and not _supports_build(release_version, hid_info.get('build') or ''):
                    resume_allowed = prior_runner == 'running'
                    raise RuntimeError(f'当前原厂底包不支持 V{release_version} 正式版，未进入升级模式，未写入。')
                up_target = None if args.ep0_variant or manual else active_upgrade_target()
                base_upgrade_available = (
                    up_target is not None
                    and str(hid_info.get('build') or '').strip() != up_target.build_string
                )
                # Explicit selection requires an exact version and protocol profile.
                matches = ((_supported_release(hid_info) and hid_info['patch_version'] == release_version)
                           if manual else _matches_patch(hid_info, args.ep0_variant))
                if (not args.restore and matches
                        and not base_upgrade_available
                        and not args.force):
                    label = EP0_VARIANT_LABELS[args.ep0_variant] + '固件' if args.ep0_variant else release_label
                    msg = (f"检测到屏幕已运行{label}（第 {hid_info['patch_version']} 版，flags={profile.flags}），"
                           "无需重复刷写。若刚完成升级，请在正常显示后保持通电至少 2 分钟。")
                    if not args.ep0_variant and _supported_release(hid_info):
                        if prior_runner == 'waiting':
                            verify_release_boot(first=hid_info)
                        return finish_release('already_latest', hid_info, msg, backup_dir=active_backup_dir)
                    print(f'  {msg}')
                    if _GUI is not None:
                        _GUI.done('already_latest', msg, backup_dir=active_backup_dir, info=hid_info)
                    # One HELLO must not bypass a pending reconnect's boot wait.
                    resume_allowed = bool(args.ep0_variant and prior_runner == 'running')
                    return 0
                # Note: for --restore, never trust `realtime=False` alone (HELLO could time out); always inspect DFU flash!
                print('  正在发送 DFU 进入指令（尚不擦写闪存，读取备份并识别版本后会再次确认）…', flush=True)
                enter_dfu_via_hid(expected_path=hid_info.get('path'))
                time.sleep(1.5)
            else:
                _require_no_screen_hid()
                print('  检测到屏幕已处于 DFU 模式（5542:1000）。', flush=True)

            step(3, total_steps, '正在等待系统识别屏幕升级接口…')
            backend, dev, ro_session = (open_dfu_with_driver_help(allow_ext_ui_read=True)
                                        if baseline else open_dfu_with_driver_help())
            run_ts = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
            # Keep transient per-run snapshots outside `args.backup` so fresh permanent backups publish via one atomic dir rename.
            run_dir = args.backup.parent / f'{args.backup.name}_runs' / run_ts
            try:
                _emit_progress('backup', 100 * 3 / total_steps, '屏幕已连接，正在备份当前固件…')
                dev_identity = _dfu_identity(dev)
                dev_serial = dev_identity['serial']
                bootloader, device_app, config = dump_flash_regions(ro_session, run_dir / 'pre')
                if baseline:
                    verify_bootloader_sanity(bootloader, make_patch.target_by_name(OFFICIAL_CLOUD_STOCK_TARGET))
                    _emit_progress('backup', 65, '正在核对屏幕资源和官方基准…')
                    paired_ui = read_baseline_ui(ro_session)
                    _checkpoint('baseline_ui', target=paired_ui.name, sha256=paired_ui.payload_sha256)
                    if switching:
                        source, original, state = make_patch.unpatch_to_stock(device_app)
                        dfu_flash.require(source == current and source.paired_ui_pack() == paired_ui
                                          and ((state == 'stock' and not hid_was_realtime)
                                               or (state == 'patched' and hid_was_realtime
                                                   and _is_verified_patch_of(device_app, original, source))),
                                          '固件、补丁或资源与屏幕应答不符，未写入。')
                        dfu_flash.require(bootloader[dfu_flash.TRIAL_ROW_OFF:][:dfu_flash.TRIAL_ROW_LEN]
                                          == dfu_flash.TRIAL_ROW_CLEARED, '试运行标志未清除，未写入。')
                        if beta_snapshot:
                            dfu_flash.require(original == public_stock and
                                              digest(device_app.rstrip(b'\xff')) == make_patch.approved_sha(
                                                  current, original, version=6), '公开版原机校验未通过，未写入。')
                            data = ro_session.read(public_ui.base, len(public_ui.padded))
                            dfu_flash.require(data == public_ui.padded, '当前屏幕资源与 419 不一致，未写入。')
                            pair = BetaV6Pair(beta_image, dfu_flash.ExternalUiPlan(beta_ui), public_ui,
                                              _save_ui_snapshot(run_dir / 'pre', data))
                            pair.verify()
                        else:
                            pair = snapshot_public_pair(ro_session, run_dir / 'pre', public_stock, public_ui, paired_ui)
            finally:
                ro_session.close()
            print(f'  本次刷前只读快照已保存到：{run_dir / "pre"}', flush=True)

            if args.restore:
                if baseline:
                    restore = _baseline_plan(device_app, paired_ui, public=public_stock,
                                             hid_build=hid_info['build'] if hid_info else None,
                                             backup_dir=args.backup, boot=bootloader, config=config, serial=dev_serial)
                    if beta_snapshot:
                        dfu_flash.require(restore.backup_dir and restore.stock_app == original,
                                          '缺少可回滚的公开版原厂备份，未写入。')
                        target = make_patch.target_by_name('beta_20261111_0021')
                        print(f'  已核验 {target.build_string} + V6，SHA-256={digest(pair.image)}', flush=True)
                        print(f'  公开版回滚备份 {restore.backup_dir}，外部资源 {pair.snapshot}', flush=True)
                        if not confirm_before_write('确认写回原机 11 月内测版 V6 和配套 UI？保留配置和壁纸。', False):
                            print('  已取消，未擦写设备。请保持供电等待屏幕启动。', flush=True)
                            return 0
                        step(4, total_steps, '写入内测版 V6 和配套 UI 并全量回读校验')
                        dfu_flash.require(_load_beta_v6(beta_snapshot, args.backup, public_ui, boot=bootloader,
                                                       serial=dev_serial, config=config) == (pair.image, pair.ui.image),
                                          '原机备份已变化，未写入。')
                        rollback = _verify_baseline_rollback(restore, run_dir / 'pre', device_app, config, dev_serial,
                                                             dfu_flash.Plan(pair.image).padded)
                        verify_confirmed_dfu_device(dev_identity)
                        try:
                            write_image_with_recovery(backend, dev, pair.image, rollback, bootloader,
                                                      restore.backup_dir, pair=pair)
                        finally:
                            reboot_silence_until = time.monotonic() + BOOT_WAIT_S
                        step(5, total_steps, '等待重启并验收内测版 V6')
                        info = wait_and_verify_boot(reboot_silence_until, True, args.backup, min_patch_version=6)
                        dfu_flash.require(info['model'] == SCREEN_MODEL, '重启后的屏幕型号不一致。')
                        verify_release_boot(target.build_string, 6, first=info)
                        return finish_release('patch', info, f'{target.build_string} + V6 启动核验通过。')
                    if pair:
                        target = make_patch.target_by_name(OFFICIAL_CLOUD_STOCK_TARGET)
                        dfu_flash.require(restore.backup_dir and restore.stock_app == original,
                                          '缺少可回滚的内测原厂备份，未写入。')
                        restore = replace(restore, target=target, stock_app=pair.stock, source_kind='public-pair',
                                          source_label='狼蛛公开版 420 + 419', build_string=target.build_string)
                else:
                    restore = resolve_restore_source(
                        device_app, bootloader, args.backup, source_mode=args.restore_source,
                        default_backup_dir=DEFAULT_BACKUP_DIR.expanduser().resolve(),
                        dev_serial=dev_serial, allow_unknown_bootloader=args.allow_unknown_bootloader, config=config,
                    )
                target = restore.target
                if restore.backup_dir is not None:
                    active_backup_dir = restore.backup_dir
                confirmed_stock_sha = digest(restore.stock_app)
                target_label = target.name if target is not None else 'custom_stock'
                build_label_str = target.build_string if target is not None else restore.build_string
                details = dict(target=target_label, build_string=build_label_str,
                               device_build_string=restore.device_build_string,
                               backup_dir=str(restore.backup_dir) if restore.backup_dir is not None else None,
                               restore_source=restore.source_kind, restore_source_label=restore.source_label,
                               device_state=restore.device_state, stock_sha256=confirmed_stock_sha,
                               sha256=confirmed_stock_sha, write_sha256=None, sectors=0, range=None)
                if baseline:
                    details['snapshot_dir'] = str(run_dir / 'pre')
                    _checkpoint('baseline_selected', target=target.name, build=target.build_string,
                                sha256=confirmed_stock_sha, state=restore.device_state)
                if restore.backup_dir is not None:
                    print(f'  恢复来源：{restore.source_label}（{restore.backup_dir}）', flush=True)
                else:
                    print(f'  恢复来源：{restore.source_label}', flush=True)
                if digest(device_app) == confirmed_stock_sha and (not args.force or restore.source_kind == 'device_stock'):
                    if baseline:
                        step(5, total_steps, '基准已匹配，等待屏幕自行启动')
                        info = _verify_baseline_boot(target)
                        msg = '官方基准及启动状态已核验，无需重复刷写。'
                        print(msg, flush=True)
                        if _GUI is not None:
                            _GUI.done('already_stock', msg, info=info, baseline_verified=True, **details)
                        return 0
                    if restore.source_kind == 'device_stock':
                        msg = (f'设备当前已运行完整未修改的原厂固件（{build_label_str}），无需恢复。'
                               '重新插拔键盘 USB 线即可回到正常显示。')
                    else:
                        msg = f'设备当前 App 区与原厂备份（{target_label}）完全一致，无需擦写。重新插拔键盘 USB 线即可回到正常显示。'
                    print(f'  校验结果：{msg}')
                    if _GUI is not None:
                        _GUI.done('already_stock', msg, **details)
                    return 0
                assert baseline or restore.backup_dir is not None
                plan = dfu_flash.Plan(_build_restore_image(restore.stock_app, device_app, target))
                details.update(write_sha256=plan.sha256, sectors=len(plan.sectors),
                               range=f'0x{plan.sectors[0]:05X}..0x{plan.end - 1:05X}')
                reconstructed = restore.source_kind == 'flash_unpatch'
                require_manifest = reconstructed or (target is None) or (active_backup_dir / 'backup_meta.json').is_file()
                tail_note = ('设备正在运行原厂代码，但闪存尾部仍有残留数据；本次恢复将清空这些扇区。'
                             if restore.device_state == 'stock_with_tail' else '')
                print(f'  将恢复原厂固件：{target_label}（{build_label_str}，共 {len(plan.sectors)} 扇区，SHA-256={confirmed_stock_sha[:16]}…）', flush=True)
                prompt = (f'确认将屏幕重置到{restore.source_label}（{build_label_str}）？'
                          '将移除补丁，只写 App 区，不改屏幕资源和配置。'
                          if baseline else tail_note + '确认将已校验的原厂备份写回屏幕 App 区（不动 Bootloader 与 Config）？')
                if pair:
                    print(f'  外部资源备份 {pair.snapshot}，SHA-256={pair.original.sha256}', flush=True)
                    prompt = (f'确认将 11 月内测版降级至公开版原厂 420，并改写外部 UI 419 '
                              f'（{len(pair.ui.sectors)} 扇区，SHA-256={pair.ui.sha256}）？'
                              '移除补丁，保留配置和壁纸。断电可能需要手动恢复。')
                if not confirm_before_write(
                    prompt,
                    args.yes,
                    details={'mode': 'restore', **details},
                ):
                    msg = '已取消恢复，未擦写设备。请保持供电，等待屏幕自行启动。'
                    print(f'  {msg}')
                    if _GUI is not None:
                        _GUI.done('cancelled', msg, **details)
                    return 0
                step(4, total_steps, '写入原厂固件并全量回读校验')
                # Re-verify backup on disk AFTER confirmation, locking the exact confirmed stock App SHA-256.
                if baseline:
                    dfu_flash.require(digest(restore.stock_app) == confirmed_stock_sha
                                      and confirmed_stock_sha in target.stock_shas, '官方基准在确认后发生变化。')
                    ref_boot, image = bootloader, _build_restore_image(restore.stock_app, device_app, target)
                    rollback = _verify_baseline_rollback(restore, run_dir / 'pre', device_app, config, dev_serial, image)
                else:
                    _, ref_boot, stock_app, _, _ = verify_backup_dir_any(
                        active_backup_dir, expected_bootloader=bootloader,
                        expected_app_sha=confirmed_stock_sha,
                        expected_serial=dev_serial, require_manifest=require_manifest,
                        expected_config_sha=digest(config) if reconstructed else None,
                        allow_custom_stock=(target is None),
                    )
                    rollback = image = _build_restore_image(stock_app, device_app, target)
                try:
                    verify_confirmed_dfu_device(dev_identity)
                    outcome = write_image_with_recovery(backend, dev, image, rollback, ref_boot, restore.backup_dir,
                                                        pair=pair)
                    _checkpoint('readback_verified', target=target_label, sectors=len(plan.sectors),
                                sha256=confirmed_stock_sha)
                    if outcome.reboot_triggered:
                        reboot_silence_until = max(reboot_silence_until, time.monotonic() + BOOT_WAIT_S)
                except BaseException:
                    # If rollback succeeded and rebooted, still enforce 20 s silence before exiting/resuming.
                    reboot_silence_until = max(reboot_silence_until, time.monotonic() + BOOT_WAIT_S)
                    raise
                step(5, total_steps, '等待重启并验收')
                info = wait_and_verify_boot(reboot_silence_until, expect_realtime=False, backup_dir=active_backup_dir)
                _require_no_dfu()
                if baseline:
                    _verify_baseline_boot(target, info)
                    msg = f"已恢复官方基准并通过启动核验。{info['build']}，当前未安装补丁。"
                    print(msg, flush=True)
                    if _GUI is not None:
                        _GUI.done('restore', msg, info=info, baseline_verified=True, **details)
                    return 0
                msg = f"验收通过！已无损恢复原厂固件：{info['model']} / {info['build']}"
                print(f'  {msg}')
                if _GUI is not None:
                    _GUI.done('restore', msg, info=info, **details)
                resume_allowed = True
                return 0

            step(4, total_steps, '自动识别固件版本并生成校验补丁' if use_prebuilt else '自动识别固件版本并编译对应补丁')
            patch_src = resolve_patch_source(
                device_app, bootloader, config, args.backup,
                dev_serial=str(dev_serial) if dev_serial else None,
                allow_unregistered_patch=args.allow_unregistered_patch,
                allow_unknown_bootloader=args.allow_unknown_bootloader,
                allow_cloud_fallback=not args.ep0_variant and not manual,
                allow_base_upgrade=not args.ep0_variant and not manual,
                hid_was_realtime=hid_was_realtime,
                hid_stock_info=hid_stock_info,
                transient_rollback_dir=run_dir / 'rollback_stock',
            )
            target = patch_src.target
            if manual:
                make_patch.release_target(target, release_version)  # recheck the actual DFU backup
                if hid_info and hid_info.get('build', '').split() != target.build_string.split():
                    raise RuntimeError('读取的底包与进入升级模式前不一致，未写入。')
            stock_app = patch_src.build_stock_app
            active_backup_dir = patch_src.backup_dir
            print(f'  识别成功：{target.name}（{target.build_string}）', flush=True)
            trial_row = bootloader[dfu_flash.TRIAL_ROW_OFF:dfu_flash.TRIAL_ROW_OFF + dfu_flash.TRIAL_ROW_LEN]
            trial_active = trial_row == dfu_flash.TRIAL_ROW_ACTIVE
            _checkpoint('backup_checked', target=target.name, build=target.build_string, trial_pending=trial_active)
            print('  刷前试运行标志：' + ('尚未确认' if trial_active else '已清除'), flush=True)
            variant_label = EP0_VARIANT_LABELS.get(args.ep0_variant, release_label)
            if patch_src.source_kind == 'official_base_upgrade':
                print(
                    f'  已验证最新官方基线（{target.build_string}），将从 {patch_src.device_build_string} 无缝升级至新基线 + '
                    f'第 {LATEST_PATCH_VERSION} 版开源补丁；你的原厂备份保留在：{active_backup_dir}',
                    flush=True,
                )
            elif patch_src.source_kind == 'official_cloud_cdn':
                print(
                    f'  已验证狼蛛官方云端基线（{target.build_string}），将基于此基线本地生成第 {LATEST_PATCH_VERSION} 版开源补丁；'
                    f'你的原厂备份保存在：{active_backup_dir}',
                    flush=True,
                )
            elif patch_src.source_kind == 'device_stock':
                if patch_src.backup_saved_new:
                    print(f'  已原子保存并校验原厂备份到：{active_backup_dir}', flush=True)
                    if active_backup_dir != args.backup:
                        print(f'  注意：原默认目录 {args.backup} 已有其他设备/构建备份，已保留不动；'
                              f'今后恢复此设备请使用 `--backup "{active_backup_dir}"`。', flush=True)
                else:
                    print(f'  已核验现有原厂备份完整匹配当前设备（保留不动）：{active_backup_dir}', flush=True)
            else:
                if patch_src.backup_saved_new:
                    print(f'  已从当前补丁无损重建并存档原厂备份到：{active_backup_dir}', flush=True)
                print(
                    f'  当前设备为已登记补丁，'
                    + (f'将使用内置 V{patch_version} {variant_label} 补丁原地升级。'
                       if use_prebuilt else f'将原地编译 V{patch_version} {variant_label} 补丁。'),
                    flush=True,
                )

            confirmed_rollback_sha = digest(patch_src.rollback_stock_app)
            build_dir = run_dir / 'build'
            if args.ep0_variant:
                image, meta = _build_ep0(stock_app, target, build_dir, args.ep0_variant)
            else:
                image, meta = _build_release(stock_app, target, build_dir, use_prebuilt=use_prebuilt,
                                             allow_unapproved=args.allow_unapproved_build, version=release_version)
            actual_sha = digest(image)
            _checkpoint('image_checked', version=patch_version, sha256=actual_sha, bytes=len(image))
            # A reset before trial confirmation can lead straight back to DFU.
            # We already hold the whole App readback, including unused sectors.
            # Do not erase the same image or issue a manifest from a read-only session.
            if (not args.force and not args.ep0_variant and patch_src.source_kind == 'device_patch'
                    and device_app == image.ljust(make_patch.APP_SIZE, b'\xff')):
                status = '试运行标志尚未清除。' if trial_active else '试运行标志已清除。'
                print(f'  整个 App 区与第 {patch_version} 版补丁完全一致。{status}等待屏幕自行启动，不重新刷写。', flush=True)
                step(5, total_steps, '等待屏幕自行启动，不重复刷写')
                info = verify_release_boot(target.build_string, patch_version)
                return finish_release('already_latest', info, f'已核对 V{patch_version} 正式版，未重复刷写，启动验证通过。',
                                      backup_dir=active_backup_dir, sectors=0, trial_pending=trial_active,
                                      build_string=target.build_string, sha256=actual_sha)
            write_image = _pad_patch_write_image(image, device_app)
            plan = dfu_flash.Plan(write_image)
            build_label = '内置补丁核验通过' if use_prebuilt else '编译并核验通过'
            print(f"  {build_label}：{meta['target']} {variant_label} v{patch_version}  SHA-256={actual_sha[:16]}… "
                  f"({len(write_image)} 字节，擦写 0x{plan.sectors[0]:05X}..0x{plan.end - 1:05X})", flush=True)
            if args.ep0_variant:
                confirm_text = f'原厂备份和 {variant_label}固件已校验。确认写入屏幕 App 区（不动 Bootloader 与 Config）？'
            elif manual:
                action = '强制刷入' if args.force else '刷入'
                confirm_text = (f'已校验备份及 {target.build_string} 对应的 V{patch_version} {variant_label}。'
                                f'保留当前原厂底包、屏幕配置和电脑上的页面。确认{action} V{patch_version}？')
            elif patch_src.source_kind == 'official_base_upgrade':
                confirm_text = (
                    f'已保留你原有的原厂备份（{patch_src.device_build_string}），'
                    f'将无缝升级至已校验的最新官方基线（{target.build_string}）+ 第 {LATEST_PATCH_VERSION} 版实时补丁。'
                    '不动 Bootloader 与 Config，确认写入？'
                )
            elif patch_src.source_kind == 'official_cloud_cdn':
                confirm_text = (
                    f'检测到未单独适配的原厂固件（{patch_src.device_build_string}，Bootloader 兼容），已完整备份你的原厂固件。'
                    f'将基于已校验的狼蛛官方云端基线写入第 {LATEST_PATCH_VERSION} 版实时补丁。'
                    '请妥善保留该原厂备份目录（换电脑或丢失备份后，自动还原仅能恢复狼蛛官方云端基线，无法逐字节找回原出厂版本）。确认写入？'
                )
            elif use_prebuilt:
                confirm_text = f'已完整备份原厂固件并校验内置 V{patch_version} 双通道 HID 正式版。确认写入屏幕 App 区（不动 Bootloader 与 Config）？'
            else:
                confirm_text = f'已完整备份原厂固件并编译校验 V{patch_version} 双通道 HID 正式版。确认写入屏幕 App 区（不动 Bootloader 与 Config）？'
            if not confirm_before_write(
                confirm_text,
                args.yes,
                details={
                    'mode': 'patch',
                    'target': target.name,
                    'build_string': target.build_string,
                    'source_kind': patch_src.source_kind,
                    'device_build_string': patch_src.device_build_string,
                    'patch_version': patch_version,
                    'flags': profile.flags,
                    'flags2': EP0_VARIANT_FLAGS[args.ep0_variant] if args.ep0_variant else profile.flags2,
                    'backup_dir': str(active_backup_dir),
                    'sha256': actual_sha,
                    'bytes': len(write_image),
                    'sectors': len(plan.sectors),
                    'range': f'0x{plan.sectors[0]:05X}..0x{plan.end - 1:05X}',
                },
            ):
                msg = '已取消写入，未擦写设备。原厂备份已保存，请保持供电，可在「屏幕固件」中验证显示。'
                print(f'  {msg}')
                if _GUI is not None:
                    _GUI.done('cancelled', msg, backup_dir=active_backup_dir)
                return 0

            # Re-read and verify complete rollback backup from disk AFTER confirmation, immediately BEFORE first erase!
            _, ref_boot, verified_rollback_app, _, _ = verify_backup_dir_any(
                active_backup_dir,
                expected_bootloader=bootloader,
                expected_app_sha=confirmed_rollback_sha,
                expected_serial=str(dev_serial) if (dev_serial and patch_src.rollback_is_custom) else None,
                require_manifest=patch_src.rollback_is_custom,
                allow_custom_stock=patch_src.rollback_is_custom,
            )

            step(5, total_steps, '安全擦写 App 区并全量回读校验')
            try:
                verify_confirmed_dfu_device(dev_identity)
                outcome = write_image_with_recovery(backend, dev, write_image, verified_rollback_app, ref_boot, active_backup_dir)
                _checkpoint('readback_verified', version=patch_version, sectors=len(plan.sectors), sha256=actual_sha)
                if outcome.reboot_triggered:
                    reboot_silence_until = max(reboot_silence_until, time.monotonic() + BOOT_WAIT_S)
            except BaseException:
                # Conservative: if rollback succeeded and rebooted, enforce 20 s silence before exiting/resuming.
                reboot_silence_until = max(reboot_silence_until, time.monotonic() + BOOT_WAIT_S)
                raise

            step(6, total_steps, '等待屏幕重启并验收实时协议')
            info = wait_and_verify_boot(
                reboot_silence_until,
                expect_realtime=True,
                backup_dir=active_backup_dir,
                min_patch_version=1 if args.allow_unapproved_build else patch_version,
                ep0_variant=args.ep0_variant,
            )
            if args.ep0_variant:
                _require_no_dfu()
            else:
                try:
                    verify_release_boot(target.build_string, patch_version, first=info)
                except (Exception, KeyboardInterrupt):
                    # A lost interface can signal a second reboot. Respect a new
                    # silence window before releasing the lock and resuming the service.
                    reboot_silence_until = time.monotonic() + BOOT_WAIT_S
                    dfu_ops.record_reboot_silence(BOOT_WAIT_S)
                    raise
            confirmation = _trial_notice(args.ep0_variant)
            if not args.ep0_variant:
                return finish_release('patch', info, f'V{patch_version} 正式版启动验证通过。{confirmation}',
                                      backup_dir=active_backup_dir)
            msg = (
                f"成功！{variant_label}已生效：{info['model']} / {info['build']}（proto={info['proto_version']}, "
                f"patch={info['patch_version']}, flags={info['flags']}, flags2=0x{int(info.get('flags2') or 0):X}）。{confirmation}"
            )
            print(f'\n{msg}')
            print(f'您的原厂备份保存在：{active_backup_dir}')
            if _GUI is not None:
                _GUI.done('patch', msg, backup_dir=active_backup_dir, info=info)
            resume_allowed = True
            return 0
        finally:
            # Enforce the 20 s HID silence window on EVERY exit path BEFORE releasing the flash lock or resuming service.
            if reboot_silence_until > time.monotonic():
                try:
                    wait_for_reboot_silence(reboot_silence_until)
                except KeyboardInterrupt:
                    print('  已中断静默等待，跳过自动恢复 neos75d（请等待满 20 秒后再操作屏幕）。', flush=True)
                    resume_allowed = False
            if flash_lock is not None:
                flash_lock.release()
                if resume_allowed and prior_runner:
                    resume_service(svc_client, True)
    except CancelledByUser as exc:
        if args.verify_display:
            if _GUI is not None:
                _GUI.done('cancelled', '已取消显示验证，未刷写固件。', display_verified=False)
            else:
                print('已取消显示验证，未刷写固件。')
            return 0
        if _GUI is not None:
            _GUI.done('cancelled', str(exc), backup_dir=active_backup_dir if active_backup_dir.is_dir() else None)
            return 0
        print(f'\n{exc}')
        return 0
    except Exception as exc:  # noqa: BLE001
        if args.verify_display or isinstance(exc, DisplayUnverified):
            message = str(exc) if isinstance(exc, DisplayUnverified) else '无法验证屏幕启动状态。' + DFU_WAIT_HINT
            if _GUI is not None:
                _GUI.error(message, code='DISPLAY_UNVERIFIED')
            else:
                print(message, file=sys.stderr)
            return 1
        if _GUI is not None:
            if isinstance(exc, DfuConnectionTimeout):
                _GUI.error(str(exc), code='DFU_TIMEOUT')
            else:
                _GUI.error(str(exc), backup_dir=active_backup_dir)
            return 1
        raise
    finally:
        if gui_bridge is not None:
            sys.stdout.flush()
            sys.stdout = orig_stdout
            _GUI = None


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print('\n已中断。', file=sys.stderr)
        raise SystemExit(130)
    except Exception as exc:  # noqa: BLE001
        print(f'\n错误：{exc}', file=sys.stderr)
        raise SystemExit(1)
