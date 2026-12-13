"""Standard-library ownership, reboot protection and USB identity checks for the DFU tools."""
from __future__ import annotations

from datetime import datetime
import errno
import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time


def default_data_dir():
    if sys.platform == 'darwin':
        base = Path.home() / 'Library' / 'Application Support'
    else:
        base = Path(os.environ.get('APPDATA') or Path.home() / '.config')
    return base / 'neos75screen'


def data_dir():
    override = os.environ.get('NEOS75_HOME')
    return Path(override) if override else default_data_dir()


def device_directories(directory=None):
    return tuple(dict.fromkeys((Path(directory or data_dir()), data_dir(), default_data_dir())))


def reboot_silence_path(directory=None):
    return Path(directory or data_dir()) / 'reboot_silence.json'


def remaining_reboot_silence(directory=None):
    try:
        until = json.loads(reboot_silence_path(directory).read_text(encoding='utf-8'))['until']
    except FileNotFoundError:
        return 0.0
    return max(0.0, until - time.time())


def _atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False)
    tmp = Path(stream.name)
    try:
        with stream:
            json.dump(value, stream)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def record_reboot_silence(seconds):
    directories = device_directories()
    until = time.time() + max(seconds, *(remaining_reboot_silence(d) for d in directories))
    for directory in directories:
        _atomic_json(reboot_silence_path(directory), {'until': until})


def require_hid_ready():
    remaining = max(remaining_reboot_silence(d) for d in device_directories())
    if remaining > 0:
        raise RuntimeError(f'屏幕重启静默期尚余 {remaining:.1f} 秒，请稍后重试。')


def acquire_win_mutex(name, timeout_ms=15 * 60 * 1000):
    import ctypes
    from ctypes import wintypes as w
    k32 = ctypes.windll.kernel32
    k32.CreateMutexW.argtypes = [w.LPVOID, w.BOOL, w.LPCWSTR]
    k32.CreateMutexW.restype = w.HANDLE
    k32.CloseHandle.argtypes = [w.HANDLE]
    k32.ReleaseMutex.argtypes = [w.HANDLE]
    k32.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
    handle = k32.CreateMutexW(None, False, name)
    if not handle:
        raise ctypes.WinError()
    if k32.WaitForSingleObject(handle, timeout_ms) not in (0, 0x80):
        k32.CloseHandle(handle)
        raise RuntimeError('另一进程正在准备工具链或刷写固件，请稍后重试。')
    return handle


def release_win_mutex(handle):
    if handle is not None:
        import ctypes
        try:
            ctypes.windll.kernel32.ReleaseMutex(handle)
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)


class FlashMutex:
    def __init__(self, directory=None):
        self.directory = Path(directory) if directory is not None else data_dir()
        self.markers = [d / 'flashing.lock' for d in device_directories(self.directory)]
        self.file = None
        self.handle = None

    def acquire(self):
        if self.file is not None or self.handle is not None:
            raise RuntimeError('当前进程已持有刷写锁')
        self.directory.mkdir(parents=True, exist_ok=True)
        if sys.platform == 'win32':
            self.handle = acquire_win_mutex(r'Local\Neos75FlashLock', 0)
        else:
            import fcntl
            # A persistent inode guards the replaceable public JSON marker, including its removal.
            lock = Path(tempfile.gettempdir()) / f'neos75screen-flashing-{os.getuid()}.mutex'
            stream = lock.open('a+b')
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BaseException:
                stream.close()
                raise
            self.file = stream
        written = []
        try:
            info = {'pid': os.getpid(), 'started_at': datetime.now().astimezone().isoformat()}
            for marker in self.markers:
                _atomic_json(marker, info)
                written.append(marker)
        except BaseException:
            try:
                for marker in written:
                    marker.unlink(missing_ok=True)
            finally:
                self._unlock()
            raise
        return self

    def _unlock(self):
        if self.file is not None:
            self.file.close()
            self.file = None
        release_win_mutex(self.handle)
        self.handle = None

    def release(self):
        if self.file is not None or self.handle is not None:
            try:
                for marker in self.markers:
                    marker.unlink(missing_ok=True)
            finally:
                self._unlock()

    __enter__ = acquire

    def __exit__(self, *_):
        self.release()


def aula_hub_running():
    try:
        if sys.platform == 'win32':
            out = subprocess.check_output(['tasklist', '/NH', '/FO', 'CSV'], text=True,
                                          errors='ignore', stderr=subprocess.DEVNULL, timeout=5)
            return any(line.lower().startswith('"aula hub.exe"') for line in out.splitlines())
        if sys.platform == 'darwin':
            out = subprocess.check_output(['ps', '-A', '-o', 'comm='], text=True, errors='ignore',
                                          stderr=subprocess.DEVNULL, timeout=5)
            return any(Path(name.strip()).name.casefold() in ('aula hub', 'aulahub', 'aula hub driver')
                       for name in out.splitlines())
    except (OSError, subprocess.SubprocessError):
        pass
    return False


CM_PROB_FAILED_INSTALL = 28  # Device Manager: drivers are not installed


def windows_dfu_problem() -> int | None:
    """Read the present DFU devnode's problem code (0 = OK, None = absent).

    A driverless device can be missing from libusb's list. Query only the
    physical USB device, never a cached instance, HID collection or interface.
    This is diagnostic information only, never a handle for flash.Session.
    """
    import ctypes
    from ctypes import wintypes as w

    cm = ctypes.WinDLL('cfgmgr32')
    cm.CM_Get_Device_ID_List_SizeW.argtypes = [w.PULONG, w.LPCWSTR, w.ULONG]
    cm.CM_Get_Device_ID_ListW.argtypes = [w.LPCWSTR, w.LPWSTR, w.ULONG, w.ULONG]
    cm.CM_Locate_DevNodeW.argtypes = [w.PULONG, w.LPCWSTR, w.ULONG]
    cm.CM_Get_DevNode_Status.argtypes = [w.PULONG, w.PULONG, w.ULONG, w.ULONG]
    device_id = r'USB\VID_5542&PID_1000'
    flags = 0x0001 | 0x0100  # CM_GETIDLIST_FILTER_ENUMERATOR | CM_GETIDLIST_FILTER_PRESENT
    size = w.ULONG()
    for _ in range(3):
        rc = cm.CM_Get_Device_ID_List_SizeW(ctypes.byref(size), device_id, flags)
        if rc:
            raise OSError(f'CM_Get_Device_ID_List_SizeW: CONFIGRET {rc:#x}')
        buf = ctypes.create_unicode_buffer(size.value)
        rc = cm.CM_Get_Device_ID_ListW(device_id, buf, size.value, flags)
        if rc != 0x1A:  # CR_BUFFER_SMALL: PnP changed between size and list
            break
    if rc:
        raise OSError(f'CM_Get_Device_ID_ListW: CONFIGRET {rc:#x}')
    ids = [s for s in buf[:].split('\0') if s.upper().startswith(device_id + '\\')]
    if not ids:
        return None
    if len(ids) != 1:
        raise ValueError(f'检测到 {len(ids)} 个 DFU 屏幕设备，请只连接一把 Neos75 键盘')
    node, status, problem = w.ULONG(), w.ULONG(), w.ULONG()
    rc = cm.CM_Locate_DevNodeW(ctypes.byref(node), ids[0], 0)
    if not rc:
        rc = cm.CM_Get_DevNode_Status(ctypes.byref(status), ctypes.byref(problem), node.value, 0)
    if rc == 0x0D:  # CR_NO_SUCH_DEVNODE: device disappeared during enumeration
        return None
    if rc:
        raise OSError(f'查询 DFU 设备状态失败 (CONFIGRET {rc:#x})')
    return problem.value if status.value & 0x0400 else 0  # DN_HAS_PROBLEM


def classify_dfu_open_error(exc, platform=sys.platform):
    code = getattr(exc, 'errno', None)
    native = getattr(exc, 'backend_error_code', None)
    msg = str(exc).lower()
    if code == errno.EBUSY or native == -6 or 'resource busy' in msg:
        return 'busy', '请关闭官方网页驱动 hub.aulacn.com、Aula Hub 或其他刷机工具。'
    if code in (errno.EACCES, errno.EPERM) or native == -3:
        return 'access', '请检查系统 USB 附件授权，或重新插拔数据线。'
    if code in (errno.ENODEV, errno.ENOENT) or native == -4:
        return 'disconnected', '设备已断开，请等待 USB 重新枚举。'
    if platform == 'win32' and (isinstance(exc, NotImplementedError) or code == getattr(errno, 'ENOTSUP', -1)
                                or native == -12 or 'winusb driver missing' in msg or 'not supported' in msg):
        return 'driver_missing', '请使用 Zadig 为 DFU 接口绑定 WinUSB。'
    return 'other', '请检查 DFU 设备连接及错误信息。'


def restore_command(backup_dir):
    command = ('powershell -ExecutionPolicy Bypass -File tools/patch_screen.ps1'
               if sys.platform == 'win32' else 'python3 -B tools/patch_screen.py')
    return f'{command} --restore --restore-source backup --backup "{backup_dir}"'


def dfu_identity(dev) -> dict[str, object]:  # noqa: ANN001
    """Capture physical USB identity for a DFU device (serial number and bus/port topology)."""
    serial = None
    try:
        if getattr(dev, 'iSerialNumber', 0):
            serial = getattr(dev, 'serial_number', None)
    except Exception:  # noqa: BLE001
        serial = None
    ports = getattr(dev, 'port_numbers', None)
    return {
        'serial': str(serial) if serial else None,
        'bus': getattr(dev, 'bus', None),
        'ports': tuple(ports) if ports else None,
        'address': getattr(dev, 'address', None),
    }


def check_dfu_identity(expected: dict[str, object], actual: dict[str, object]) -> None:
    """Verify reopened DFU device matches physical USB topology AND serial (bootloader reports a generic
    shared serial like 'UB32', so serial alone NEVER identifies a unit; physical bus+ports are required)."""
    if expected.get('serial') and actual.get('serial') != expected.get('serial'):
        raise RuntimeError(f'DFU 设备序列号不匹配（原 {expected["serial"]}，现 {actual.get("serial")}），已拒绝写入。')
    if expected.get('bus') is None or not expected.get('ports'):
        raise RuntimeError('无法获取 DFU 设备的物理 USB 端口链（bus + port_numbers），已停止写入以防止误刷其他设备。')
    if actual.get('bus') != expected.get('bus') or actual.get('ports') != expected.get('ports'):
        raise RuntimeError(
            f'DFU 设备物理端口位置已变化（原 bus={expected["bus"]} ports={expected["ports"]}，'
            f'现 bus={actual.get("bus")} ports={actual.get("ports")}），已拒绝写入。'
        )


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == 'win32':
        import ctypes
        from ctypes import wintypes as w
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
        kernel.OpenProcess.restype = w.HANDLE
        kernel.GetExitCodeProcess.argtypes = [w.HANDLE, ctypes.POINTER(w.DWORD)]
        kernel.CloseHandle.argtypes = [w.HANDLE]
        h = kernel.OpenProcess(0x1000, False, pid)
        if not h:
            # ERROR_INVALID_PARAMETER means no such PID. Access denied can mean a live owner.
            return ctypes.get_last_error() != 87
        try:
            code = w.DWORD()
            ok = kernel.GetExitCodeProcess(h, ctypes.byref(code))
            return not ok or code.value == 259  # STILL_ACTIVE
        finally:
            kernel.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except ProcessLookupError:
        return False


def _live_marker(path):
    try:
        info = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return None
    pid = info['pid']
    if type(pid) is not int or pid <= 0:
        raise ValueError(f'{path.name} 的 PID 无效')
    return info if pid_alive(pid) else None


def direct_probe_allowed():
    """Setup may fall back to direct HID only if all ownership records are idle."""
    try:
        return not any(_live_marker(d / 'service.json') or _live_marker(d / 'flashing.lock')
                       or remaining_reboot_silence(d) > 0 for d in device_directories())
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return False


def running_service_status(directory):
    """Return verified status, None for a dead/absent owner, or fail closed."""
    try:
        info = _live_marker(Path(directory) / 'service.json')
        if info is None:
            return None

        def get(path, headers):
            conn = http.client.HTTPConnection('127.0.0.1', int(info['port']), timeout=2)
            try:
                conn.request('GET', path, headers=headers)
                response = conn.getresponse()
                if response.status != 200:
                    raise ValueError(f'{path} HTTP {response.status}')
                return json.loads(response.read())
            finally:
                conn.close()

        health = get('/api/health', {})
        if health['ok'] is not True or health['pid'] != info['pid']:
            raise ValueError('健康检查与服务记录不匹配')
        status = get('/api/status', {'X-Neos75-Token': info['token']})
        if status['service']['pid'] != info['pid']:
            raise ValueError('服务 PID 已变化')
        if not isinstance(status.get('runner'), dict) or not isinstance(status.get('device'), dict):
            raise ValueError('缺少屏幕状态')
        return status
    except (OSError, http.client.HTTPException, ValueError, TypeError, KeyError, OverflowError) as exc:
        raise RuntimeError('无法确认 neos75d 已释放屏幕，请先停止 neos75d（neos75ctl stop）再试。') from exc


def find_libusb_library(candidate=None):
    """Locate libusb-1.0 shared library for pyusb across x64 and arm64 bundles.

    Prefers `libusb-package` (installed on macOS arm64/x64 and Windows x64), then falls back
    to the bundled `flasher/libusb/libusb-1.0.dll` shipped for Windows arm64 builds, and finally
    to `ctypes.util.find_library`.
    """
    try:
        import libusb_package
        found = libusb_package.find_library(candidate)
        if found:
            return found
    except ImportError:
        pass
    lib_name = 'libusb-1.0.dll' if sys.platform == 'win32' else ('libusb-1.0.dylib' if sys.platform == 'darwin' else 'libusb-1.0.so')
    bundled_candidates = [
        Path(__file__).resolve().parent.parent / 'libusb' / lib_name,
    ]
    neos_root = os.environ.get('NEOS75_ROOT')
    if neos_root:
        bundled_candidates.append(Path(neos_root) / 'flasher' / 'libusb' / lib_name)
    for path in bundled_candidates:
        if path.is_file():
            return str(path)
    import ctypes.util
    return ctypes.util.find_library(candidate or 'usb-1.0')
