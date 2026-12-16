"""macOS child of bench_ep0._exclusive. No independent device or service entry point.

hidapi uses IOHIDDeviceSetReport on macOS. Output cannot explicitly select EP0,
so use it only for ordinary interrupt traffic. Feature uses the same HID handle.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import ctypes as ct
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import time

from neos75screen import constants as c, transport


def _screen():
    if sys.platform != "darwin":
        raise RuntimeError("此发送器只支持 macOS")
    hid = transport._hidapi()
    if hid is None:
        raise RuntimeError("缺少 hidapi")
    # Read the option from the actual extension used by HidapiTransport, not a
    # separate Homebrew copy. Never change a process-global hidapi setting.
    exclusive = getattr(ct.CDLL(hid.__file__), "hid_darwin_get_open_exclusive", None)
    if not exclusive or exclusive() != 1:
        raise RuntimeError("无法确认 hidapi 在 macOS 上使用独占打开")
    screens = transport._enumerate_screens(hid)
    if len(screens) != 1 or screens[0].interface_number not in (None, -1, 0):
        raise RuntimeError(f"需要唯一的 Neos75 屏幕 HID 接口 0，检测到 {len(screens)} 个候选")
    return hid, screens[0].path


def _feature_bytes(device):
    # Match exactly the two lab descriptors emitted by firmware/ep0_bench.h.
    prefix = bytes.fromhex("06 60 ff 09 61 a1 01 09 62 15 00 26 ff 00 95 40 75 08 81 02 09 03 "
                           "75 08 91 02 09 04 96")
    desc = bytes(device.get_report_descriptor())
    for size in (1024, 2048):
        if desc == prefix + size.to_bytes(2, "little") + bytes.fromhex("b1 02 c0"):
            return size
    raise RuntimeError("HID 描述符不符合 LAB 或 WIDE 的 Feature 格式")


def _usb_session(path):
    """Bind the HID registry entry to its USB session and already published IF1."""
    prefix, _, entry = os.fsdecode(path).partition(":")
    if prefix != "DevSrvsID" or not entry.isdecimal():
        raise RuntimeError("无法确定屏幕的 IORegistry 标识")
    raw = subprocess.check_output(["/usr/sbin/ioreg", "-p", "IOService", "-a", "-r", "-c", "IOUSBHostDevice"],
                                  timeout=2)
    roots = plistlib.loads(raw) if raw else []
    if isinstance(roots, dict):
        roots = [roots]

    def tree(node):
        yield node
        for child in node.get("IORegistryEntryChildren", ()):
            yield from tree(child)

    # A hub can be the outermost IOUSBHostDevice. Ignore other nodes that
    # merely repeat the VID/PID (notably IOUSBHostInterface children).
    matches = {}
    for entry_root in roots:
        for node in tree(entry_root):
            if (node.get("idVendor"), node.get("idProduct")) != (c.VID, c.PID):
                continue
            if "bInterfaceNumber" not in node and node.get("sessionID"):
                matches[node.get("IORegistryEntryID", id(node))] = node
    if len(matches) != 1:
        raise RuntimeError("无法确定唯一的屏幕 USB 会话")
    root = next(iter(matches.values()))

    def interfaces(number, kind):
        return [node for node in tree(root)
                if (node.get("bInterfaceNumber"), node.get("bInterfaceClass")) == (number, kind)]

    hid, vendor = interfaces(0, 3), interfaces(1, 0xFF)
    if (len(hid) != 1 or len(vendor) != 1
            or not any(d.get("IORegistryEntryID") == int(entry) for d in tree(hid[0]))):
        # Darwin libusb may try to configure an unpublished interface. Never claim in that case.
        raise RuntimeError("未找到同一屏幕上已就绪的 HID 接口 0 和厂商接口 1")
    return root["sessionID"]


# Prefixes of libusb's public descriptor structures. Only read element 0 of
# each alternate setting and endpoint list, and check their lengths first.
class _Endpoint(ct.Structure):
    _fields_ = [("header", ct.c_uint8 * 2), ("address", ct.c_uint8), ("attributes", ct.c_uint8),
                ("packet_size", ct.c_uint16)]


class _Alt(ct.Structure):
    _fields_ = [("header", ct.c_uint8 * 2), ("number", ct.c_uint8), ("alt", ct.c_uint8),
                ("count", ct.c_uint8), ("kind", ct.c_uint8), ("rest", ct.c_uint8 * 3),
                ("endpoints", ct.POINTER(_Endpoint))]


class _Interface(ct.Structure):
    _fields_ = [("settings", ct.POINTER(_Alt)), ("count", ct.c_int)]


class _Config(ct.Structure):
    _fields_ = [("header", ct.c_uint8 * 4), ("count", ct.c_uint8), ("value", ct.c_uint8),
                ("rest", ct.c_uint8 * 3), ("interfaces", ct.POINTER(_Interface))]


def _libusb():
    from tools.dfu_ops import find_libusb_library

    path = find_libusb_library("usb-1.0") or next(
        (p for p in ("/opt/homebrew/lib/libusb-1.0.dylib", "/usr/local/lib/libusb-1.0.dylib")
         if Path(p).is_file()), None)
    if not path:
        raise RuntimeError("Bulk 需要带 libusb_get_session_data 的 libusb-1.0")
    lib = ct.CDLL(path)
    ptr, num, cfg = ct.c_void_p, ct.c_int, ct.POINTER(_Config)
    signatures = {
        "init": (num, ct.POINTER(ptr)), "exit": (None, ptr),
        "get_device_list": (ct.c_ssize_t, ptr, ct.POINTER(ct.POINTER(ptr))),
        "free_device_list": (None, ct.POINTER(ptr), num), "get_session_data": (ct.c_ulong, ptr),
        "get_device_descriptor": (num, ptr, ptr), "get_active_config_descriptor": (num, ptr, ct.POINTER(cfg)),
        "free_config_descriptor": (None, cfg), "open": (num, ptr, ct.POINTER(ptr)), "close": (None, ptr),
        "claim_interface": (num, ptr, num), "release_interface": (num, ptr, num),
        "bulk_transfer": (num, ptr, ct.c_uint8, ct.c_char_p, num, ct.POINTER(num), ct.c_uint),
    }
    for name, (result, *args) in signatures.items():
        fn = getattr(lib, "libusb_" + name, None)
        if fn is None:
            raise RuntimeError(f"libusb 缺少 libusb_{name}")
        fn.restype, fn.argtypes = result, args
    return lib


def _check(rc, operation):
    if rc < 0:
        raise OSError(f"libusb {operation} 失败，错误码 {rc}")
    return rc


def _verify_bulk(config):
    if (config.count, config.value) == (2, 1) and config.interfaces:
        vendor = config.interfaces[1]
        if vendor.count == 1 and vendor.settings:
            alt = vendor.settings[0]
            if (alt.number, alt.alt, alt.kind, alt.count) == (1, 0, 0xFF, 1) and alt.endpoints:
                ep = alt.endpoints[0]
                if (ep.address, ep.attributes, ep.packet_size) == (0x03, 2, 64):
                    return
    raise RuntimeError("活动 USB 配置不包含预期的接口 1、Bulk OUT 0x03、64 字节端点")


@contextmanager
def _bulk(path):
    session = _usb_session(path)
    lib = _libusb()
    with ExitStack() as stack:
        ctx, devices = ct.c_void_p(), ct.POINTER(ct.c_void_p)()
        _check(lib.libusb_init(ct.byref(ctx)), "init")
        stack.callback(lib.libusb_exit, ctx)
        count = _check(lib.libusb_get_device_list(ctx, ct.byref(devices)), "get_device_list")
        stack.callback(lib.libusb_free_device_list, devices, 1)
        matches = [dev for dev in devices[:count] if lib.libusb_get_session_data(dev) == session]
        if len(matches) != 1:
            raise RuntimeError("libusb 未找到同一台屏幕")
        dev = matches[0]
        desc = ct.create_string_buffer(18)
        _check(lib.libusb_get_device_descriptor(dev, desc), "get_device_descriptor")
        if desc.raw[8:14] != c.VID.to_bytes(2, "little") + c.PID.to_bytes(2, "little") + b"\x01\x06":
            raise RuntimeError("Bulk 实验设备的 VID、PID 或版本不符")
        config = ct.POINTER(_Config)()
        _check(lib.libusb_get_active_config_descriptor(dev, ct.byref(config)), "get_active_config_descriptor")
        stack.callback(lib.libusb_free_config_descriptor, config)
        _verify_bulk(config.contents)
        handle = ct.c_void_p()
        _check(lib.libusb_open(dev, ct.byref(handle)), "open")
        stack.callback(lib.libusb_close, handle)
        if _usb_session(path) != session:
            raise RuntimeError("屏幕 USB 会话已变化")
        _check(lib.libusb_claim_interface(handle, 1), "claim_interface")
        stack.callback(lib.libusb_release_interface, handle, 1)

        def send(data):
            if type(data) is not bytes or not 64 <= len(data) <= 65536 or len(data) % 64:
                raise ValueError("Bulk 数据必须为 1–1024 个完整的 64 字节块")
            written = ct.c_int()
            _check(lib.libusb_bulk_transfer(handle, 3, data, len(data), ct.byref(written), 2000), "bulk_transfer")
            if written.value != len(data):
                raise OSError(f"Bulk 短写 {written.value}/{len(data)}")

        yield send


def worker(counts, tx, options, run_benchmark):
    """Called in the watchdog child after the parent has locked and paused the service."""
    try:
        options.validate()
        if options.sender not in ("python", "precheck") or options.mode not in (
                "ep2", "feature", "feature-late", "feature-dual", "bulk"):
            raise ValueError("macOS 支持 python/precheck 的 EP2、Feature 和 Bulk，不能强制 Output 走 EP0")
        hid, path = _screen()
        with transport.HidapiTransport(hid, path) as t, ExitStack() as stack:
            width = _feature_bytes(t._dev) if options.blocks > 1 else None
            heartbeat, transfer = time.monotonic(), None

            def tick():
                nonlocal heartbeat
                if time.monotonic() - heartbeat >= 0.5:
                    tx.send(None)
                    heartbeat = time.monotonic()

            def feature(data):
                if width is None or len(data) != width:
                    raise RuntimeError("Feature 报告长度不符")
                packet = bytes([c.REPORT_ID]) + data
                with t._write_lock:
                    sent = t._dev.send_feature_report(packet)
                if sent != len(packet):
                    raise OSError(f"Feature 短写 {sent}/{len(packet)}")
                tick()

            def bulk(data):
                nonlocal transfer
                # Delay USB access until the first guarded probe, after HELLO and START.
                if transfer is None:
                    transfer = stack.enter_context(_bulk(path))
                transfer(data)
                tick()

            result = run_benchmark(t, feature, counts, options=options, heartbeat=tick,
                                   feature_bytes=width, bulk_send=bulk if options.mode == "bulk" else None)
    except Exception as exc:
        result = dict(ok=False, error=str(exc) or type(exc).__name__)
    tx.send(result)
