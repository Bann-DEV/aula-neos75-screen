"""Windows inbox driver selection for the two physical Neos75 USB modes.

Launched with an isolated interpreter. No caller-supplied paths, hardware IDs,
INF sections or commands. The elevated process repeats all eligibility checks.
"""
from __future__ import annotations

import ctypes as c
from ctypes import wintypes as w
from contextlib import contextmanager
import hashlib
from pathlib import Path
import subprocess
import sys
import time
import uuid

DFU = r'USB\VID_5542&PID_1000'
HID = r'USB\VID_5542&PID_0001'
TARGETS = {
    'dfu': (DFU, 'UBEST DFU Screen Firmware Update', r'USB\Class_FE&SubClass_01&Prot_02', 'WinUSB'),
    'hid': (HID, 'AULA-Neos75 Screen', r'USB\Class_03', 'HidUsb'),
}
INTERFACE = '{6C86F8B1-ECDE-4A46-8119-61741930E273}'


def eligible(mode, instance, product, compatible, service, problem):
    hardware, name, usb_class, _ = TARGETS[mode]
    if (instance.upper().rpartition('\\')[0] != hardware or product.strip() != name
            or usb_class.upper() not in {value.upper() for value in compatible}):
        return False
    if mode == 'dfu':
        return problem == 28 and not service
    return service.casefold() in ('winusb', 'libusbk', 'libusb0') and problem == 0


class _Struct(c.Structure):
    def __init__(self):
        super().__init__()
        self.size = c.sizeof(self)


D, P, W = w.DWORD, c.c_void_p, c.c_wchar


class Device(_Struct):
    _fields_ = [('size', D), ('guid', D * 4), ('node', D), ('reserved', P)]


class Params(_Struct):
    _fields_ = [('size', D), ('flags', D), ('flags_ex', D), ('handles', P * 5),
                ('reserved', D), ('path', W * 260)]


class Driver(_Struct):
    _fields_ = [('size', D), ('kind', D), ('reserved', P), ('description', W * 256),
                ('manufacturer', W * 256), ('provider', W * 256), ('date', w.FILETIME),
                ('version', c.c_ulonglong)]


class Detail(_Struct):
    _fields_ = [('size', D), ('date', w.FILETIME), ('offset', D), ('length', D), ('reserved', P),
                ('section', W * 256), ('path', W * 260), ('description', W * 256), ('hardware', W)]


class Execute(_Struct):
    _fields_ = [('size', D), ('mask', D), ('window', P), ('verb', w.LPCWSTR), ('file', w.LPCWSTR),
                ('args', w.LPCWSTR), ('directory', w.LPCWSTR), ('show', c.c_int), ('instance', P),
                ('items', P), ('class_name', P), ('class_key', P), ('hot_key', D), ('icon', P), ('process', P)]


def _check(ok):
    if not ok:
        raise c.WinError(c.get_last_error())


def _dll(name):
    return c.WinDLL(name, use_last_error=True, winmode=0x800)  # LOAD_LIBRARY_SEARCH_SYSTEM32


@contextmanager
def _drivers(mode):
    """Build a global, single-INF list. A driverless devnode has no USBDevice class yet."""
    api = _dll('setupapi')
    api.SetupDiCreateDeviceInfoList.restype = P
    handle = P(api.SetupDiCreateDeviceInfoList(None, None))
    _check(handle.value != P(-1).value)
    try:
        root = c.create_unicode_buffer(260)
        _check(0 < _dll('kernel32').GetSystemWindowsDirectoryW(root, len(root)) < len(root))
        inf, section = ('winusb.inf', 'WINUSB') if mode == 'dfu' else ('input.inf', 'HID_Inst')
        path = Path(root.value, 'INF', inf)
        params = Params()
        _check(api.SetupDiGetDeviceInstallParamsW(handle, None, c.byref(params)))
        params.flags |= 0x10000  # DI_ENUMSINGLEINF
        params.flags_ex |= 0x800  # DI_FLAGSEX_ALLOWEXCLUDEDDRVS
        params.path = str(path)
        _check(api.SetupDiSetDeviceInstallParamsW(handle, None, c.byref(params)))
        _check(api.SetupDiBuildDriverInfoList(handle, None, 1))  # SPDIT_CLASSDRIVER
        index = 0
        while True:
            driver = Driver()
            if not api.SetupDiEnumDriverInfoW(handle, None, 1, index, c.byref(driver)):
                _check(c.get_last_error() == 259)
                raise RuntimeError(f'找不到 Windows 内置 {inf} 的 {section} 驱动。')
            index += 1
            buf = c.create_string_buffer(32768)
            detail = Detail.from_buffer(buf)
            detail.size = c.sizeof(Detail)
            _check(api.SetupDiGetDriverInfoDetailW(handle, None, c.byref(driver), buf, len(buf), None))
            if Path(detail.path) != path or detail.section.casefold() != section.casefold():
                continue
            # input.inf also uses HID_Inst for specific keyboards and mice.
            addr = c.addressof(buf) + Detail.hardware.offset
            ids = c.wstring_at(addr, detail.offset + detail.length).upper().split('\0')
            if mode == 'dfu' and ids[0] != r'USB\MS_COMP_WINUSB':
                continue
            if mode == 'hid' and r'USB\CLASS_03' not in ids:
                continue
            _check(api.SetupDiSetSelectedDriverW(handle, None, c.byref(driver)))
            yield api, handle
            return
    finally:
        api.SetupDiDestroyDeviceInfoList(handle)


def _inspect(mode):
    """Only one present physical screen, with the expected bus-reported product and USB class."""
    import winreg

    cm = _dll('cfgmgr32')
    size = D()
    flags = 0x101  # CM_GETIDLIST_FILTER_ENUMERATOR | CM_GETIDLIST_FILTER_PRESENT
    if cm.CM_Get_Device_ID_List_SizeW(c.byref(size), 'USB', flags):
        raise RuntimeError('无法读取 USB 设备列表。')
    buf = c.create_unicode_buffer(size.value)
    if cm.CM_Get_Device_ID_ListW('USB', buf, size.value, flags):
        raise RuntimeError('设备列表已变化，请重试。')
    ids = [s for s in buf[:].split('\0') if s.upper().rpartition('\\')[0] in (DFU, HID)]
    if len(ids) != 1 or ids[0].upper().rpartition('\\')[0] != TARGETS[mode][0]:
        raise RuntimeError('未找到唯一匹配的屏幕接口，请只连接一把键盘并重新检查。')
    instance = ids[0]
    node, status, code = D(), D(), D()
    if (cm.CM_Locate_DevNodeW(c.byref(node), instance, 0)
            or cm.CM_Get_DevNode_Status(c.byref(status), c.byref(code), node, 0)):
        raise RuntimeError('屏幕接口已离线。')
    # DEVPKEY_Device_BusReportedDeviceDesc, never a user-editable friendly name.
    prop = uuid.UUID('540b947e-8b40-45bc-a8a2-6a0b894cbda2').bytes_le + (4).to_bytes(4, 'little')
    name, kind = c.create_unicode_buffer(256), D()
    size.value = c.sizeof(name)
    if cm.CM_Get_DevNode_PropertyW(node, prop, c.byref(kind), name, c.byref(size), 0) or kind.value != 18:
        raise RuntimeError('无法确认屏幕硬件名称。')
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, rf'SYSTEM\CurrentControlSet\Enum\{instance}') as key:
        compatible = winreg.QueryValueEx(key, 'CompatibleIDs')[0]
        try:
            service = winreg.QueryValueEx(key, 'Service')[0]
        except FileNotFoundError:
            service = ''
    return instance, name.value, compatible, service, code.value if status.value & 0x400 else 0


def _target(mode):
    facts = _inspect(mode)
    if not eligible(mode, *facts):
        raise RuntimeError('设备身份或驱动状态不符合修复条件，未更改驱动。')
    return facts[0]


def _install(mode, instance):
    import winreg

    with _drivers(mode) as (api, handle):
        dev, driver, reboot = Device(), Driver(), w.BOOL()
        # DIOD_INHERIT_CLASSDRVS inherits the selected single-INF driver across setup classes.
        _check(api.SetupDiOpenDeviceInfoW(handle, instance, None, 2, c.byref(dev)))
        _check(api.SetupDiGetSelectedDriverW(handle, c.byref(dev), c.byref(driver)))
        if instance != _target(mode):
            return 21
        added = False
        key = None
        try:
            if mode == 'dfu':
                # The generic WinUSB node needs an interface GUID before first start.
                api.SetupDiOpenDevRegKey.restype = P
                key = api.SetupDiOpenDevRegKey(handle, c.byref(dev), 1, 0, 1, winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE)
                if key == P(-1).value:
                    key = None
                    _check(False)
                try:
                    values, kind = winreg.QueryValueEx(key, 'DeviceInterfaceGUIDs')
                    if kind != winreg.REG_MULTI_SZ or not values:
                        return 22
                except FileNotFoundError:
                    winreg.SetValueEx(key, 'DeviceInterfaceGUIDs', 0, winreg.REG_MULTI_SZ, [INTERFACE])
                    added = True
            try:
                _check(_dll('newdev').DiInstallDevice(None, handle, c.byref(dev), c.byref(driver), 0, c.byref(reboot)))
            except OSError:
                if added:
                    winreg.DeleteValue(key, 'DeviceInterfaceGUIDs')
                raise
            return 24 if reboot.value else 0
        finally:
            if key is not None:
                winreg.CloseKey(key)


class AuthorizationCancelled(Exception):
    pass


def _elevate(mode, digest):
    shell, kernel = _dll('shell32'), _dll('kernel32')
    run = Execute()
    run.mask = 0x40 | 0x100 | 0x400  # keep process handle, synchronous launch, no error UI
    run.verb, run.file = 'runas', sys.executable
    run.args = subprocess.list2cmdline(['-I', '-S', '-B', str(Path(__file__).resolve()), mode, digest])
    if not shell.ShellExecuteExW(c.byref(run)):
        if c.get_last_error() == 1223:
            raise AuthorizationCancelled('已取消 Windows 授权。')
        _check(False)
    process = P(run.process)
    try:
        _check(kernel.WaitForSingleObject(process, -1) == 0)
        result = D()
        _check(kernel.GetExitCodeProcess(process, c.byref(result)))
        return result.value
    finally:
        kernel.CloseHandle(process)


def _digest(instance):
    return hashlib.sha256(instance.upper().encode('utf-8')).hexdigest()


def bind(mode):
    if sys.platform != 'win32' or mode not in TARGETS:
        raise RuntimeError('此操作仅支持 Windows 屏幕接口。')
    instance = _target(mode)
    rc = _elevate(mode, _digest(instance))
    if rc in (21, 22):
        raise RuntimeError('屏幕接口或驱动配置已变化，未切换驱动。请保持连接并重新检查。')
    if rc == 24:
        raise RuntimeError('Windows 要求重启电脑才能完成驱动切换，请先保持屏幕供电并等待启动。')
    if rc:
        reason = f'WinError {rc & 0xffff}' if rc >> 16 == 1 else str(rc)
        raise RuntimeError(f'Windows 驱动切换未完成（{reason}），已停止。请检查设备管理器中的屏幕驱动。')
    for _ in range(30):
        try:
            current, _, _, service, problem = _inspect(mode)
        except (OSError, RuntimeError):
            pass
        else:
            if current != instance:
                break
            if not problem and service.casefold() == TARGETS[mode][3].casefold():
                return
        time.sleep(0.4)
    raise RuntimeError('未确认原屏幕接口的驱动已就绪，未写入固件。请保持供电并重新检查。')


def main(args):
    if args == ['check-infs']:
        for mode in TARGETS:
            with _drivers(mode):
                print(f'{mode}: inbox driver available')
        return 0
    if len(args) != 2 or args[0] not in TARGETS:
        return 20
    mode, digest = args
    instance = _target(mode)
    if _digest(instance) != digest:
        return 21
    return _install(mode, instance)


if __name__ == '__main__':
    try:
        sys.exit(main(sys.argv[1:]))
    except OSError as exc:
        # The elevated helper has no console. Preserve the native error code.
        if len(sys.argv) == 3 and sys.argv[1] in TARGETS and getattr(exc, 'winerror', None):
            sys.exit(0x10000 | (exc.winerror & 0xffff))
        raise
