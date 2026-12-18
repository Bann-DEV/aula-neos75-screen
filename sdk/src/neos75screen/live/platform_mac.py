"""macOS widget inputs. Importing this module never opens a device or requests permission."""
from __future__ import annotations

import ctypes as ct
import json
import os
import select
import struct
import subprocess
from pathlib import Path

from . import library


def helper_path() -> Path | None:
    helpers = Path(os.environ.get("NEOS75_HELPERS") or library.ROOT / "helpers")
    for path in (helpers / "Neos75Helper", library.ROOT / "native/macos/build/Neos75Helper"):
        if path.is_file() and os.access(path, os.X_OK):
            return path
    return None


def _open(command, *args):
    helper = helper_path()
    if not helper:
        raise FileNotFoundError("Neos75Helper 未构建")
    return subprocess.Popen([helper, command, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)


def _close(proc):
    proc.stdin.close()  # EOF asks the helper to dismantle its tap before exiting
    try:
        proc.wait(timeout=1.5)
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    finally:
        proc.stdout.close()


def _iokit_gpu() -> int | None:
    """Read just the utilization number through public IOKit/CoreFoundation C APIs."""
    root = "/System/Library/Frameworks"
    io = ct.CDLL(f"{root}/IOKit.framework/IOKit")
    cf = ct.CDLL(f"{root}/CoreFoundation.framework/CoreFoundation")
    ptr, uint, out = ct.c_void_p, ct.c_uint32, ct.byref

    def bind(lib, name, result, *args):
        fn = getattr(lib, name)
        fn.argtypes, fn.restype = args, result
        return fn

    matching = bind(io, "IOServiceMatching", ptr, ct.c_char_p)
    services = bind(io, "IOServiceGetMatchingServices", ct.c_int, uint, ptr, ct.POINTER(uint))
    next_service = bind(io, "IOIteratorNext", uint, uint)
    release_io = bind(io, "IOObjectRelease", ct.c_int, uint)
    prop = bind(io, "IORegistryEntryCreateCFProperty", ptr, uint, ptr, ptr, uint)
    key = bind(cf, "CFStringCreateWithCString", ptr, ptr, ct.c_char_p, uint)
    lookup = bind(cf, "CFDictionaryGetValue", ptr, ptr, ptr)
    number = bind(cf, "CFNumberGetValue", ct.c_bool, ptr, ct.c_int, ptr)
    type_id = bind(cf, "CFGetTypeID", ct.c_ulong, ptr)
    dict_type = bind(cf, "CFDictionaryGetTypeID", ct.c_ulong)()
    number_type = bind(cf, "CFNumberGetTypeID", ct.c_ulong)()
    release = bind(cf, "CFRelease", None, ptr)
    iterator = uint()
    if services(0, matching(b"IOAccelerator"), out(iterator)) != 0:
        return None
    stats_key = key(None, b"PerformanceStatistics", 0x08000100)
    util_key = key(None, b"Device Utilization %", 0x08000100)
    gpu = None
    try:
        while service := next_service(iterator):
            try:
                stats = prop(service, stats_key, None, 0)
                if stats:
                    try:
                        v = lookup(stats, util_key) if type_id(stats) == dict_type else None
                        n = ct.c_double()
                        if v and type_id(v) == number_type and number(v, 13, out(n)) and 0 <= n.value <= 100:
                            gpu = max(gpu or 0, round(n.value))
                    finally:
                        release(stats)
            finally:
                release_io(service)
    finally:
        release(stats_key)
        release(util_key)
        release_io(iterator)
    return gpu


class _JsonLines:
    def __init__(self, command, *args):
        self.proc = _open(command, *args)
        self.buffer = bytearray()

    def read(self, timeout):
        if not select.select([self.proc.stdout], [], [], timeout)[0]:
            return []
        chunk = os.read(self.proc.stdout.fileno(), 65536)
        if not chunk:
            raise EOFError("Neos75Helper JSON stream ended")
        self.buffer.extend(chunk)
        rows = []
        while (end := self.buffer.find(b"\n")) >= 0:
            rows.append(json.loads(self.buffer[:end]))
            del self.buffer[:end + 1]
        return rows

    def close(self):
        _close(self.proc)


def watch_displays(stopped, notify):
    stream = _JsonLines("display-watch")
    try:
        while not stopped.is_set():
            for item in stream.read(0.5):
                if isinstance(item.get("off"), bool):
                    notify(item["off"])
    finally:
        stream.close()


class MacSystemSensors:
    def __init__(self):
        self._stream = None
        self._last = {}

    def read(self) -> dict:
        values = {}
        try:
            if self._stream is None:
                self._stream = _JsonLines("sensors", "--interval", "2")
            rows = self._stream.read(0 if self._last else 1)
            if rows:
                self._last = rows[-1]
            values = self._last
        except (OSError, EOFError, ValueError):
            self.close()
        if not values:
            try:
                values = {"gpu": _iokit_gpu()}
            except (AttributeError, OSError):
                pass

        def reading(key, lo, hi):
            v = values.get(key)
            return round(v) if type(v) in (float, int) and lo <= v <= hi else None

        gpu_temp = reading("gpu_temp_c", 10, 115)
        soc_temp = reading("soc_temp_c", 10, 115)
        state = values.get("thermal_state")
        return {"gpu": reading("gpu", 0, 100), "gpu_temp_c": gpu_temp, "soc_temp_c": soc_temp,
                "temp": gpu_temp if gpu_temp is not None else soc_temp,
                "temp_source": "gpu" if gpu_temp is not None else "soc" if soc_temp is not None else None,
                "thermal_state": state if state in ("nominal", "fair", "serious", "critical") else None}

    def close(self):
        if self._stream is not None:
            self._stream.close()
            self._stream = None
        self._last = {}


class CaptureError(OSError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class MacAudioCapture:
    """Nonblocking frame reader. A batch contains PCM from exactly one format generation."""
    sample_rate = 0
    channels = 2
    sample_fmt = "f32"
    device_id = ""
    generation = 0
    MAX_FRAME = 1 << 20

    def __init__(self, opener=None):
        self._opener = opener or _open
        self._buffer = bytearray()
        self._eof = False

    def __enter__(self):
        self._proc = self._opener("audio-tap")
        os.set_blocking(self._proc.stdout.fileno(), False)
        return self

    def __exit__(self, *_):
        _close(self._proc)

    def default_device_id(self):
        return self.device_id  # the helper watches HAL and sends a fresh format frame

    def read_packets(self):
        if not self._eof:
            try:
                chunk = os.read(self._proc.stdout.fileno(), 65536)
                return self._parse(chunk)
            except BlockingIOError:
                pass
        return self._parse(None)

    def _parse(self, chunk):
        # None means no bytes available; an empty read is EOF.
        if chunk is not None:
            self._buffer.extend(chunk)
            self._eof = not chunk
        packets = []
        buf = self._buffer
        while len(buf) >= 8:
            magic, length = struct.unpack_from("<4sI", buf)
            if magic not in (b"N75A", b"N75J") or length > self.MAX_FRAME:
                raise ValueError("Invalid Neos75Helper frame header")
            end = 8 + length
            if end > len(buf) or (packets and magic == b"N75J"):
                break
            payload = bytes(buf[8:end])
            del buf[:end]
            if magic == b"N75J":
                row = json.loads(payload)
                if row["type"] == "error":
                    raise CaptureError(row["code"], row["message"])
                if (row["type"] != "format" or row["sample_fmt"] != "f32" or row["channels"] != 2
                        or not 0 < row["sample_rate"] <= 768000):
                    raise ValueError("Invalid tap format")
                self.device_id, self.sample_rate = str(row["device_id"]), int(row["sample_rate"])
                self.generation += 1
            else:
                if not self.sample_rate or not length or length % (4 * self.channels):
                    raise ValueError("Misaligned PCM or missing format")
                packets.append((payload, length // (4 * self.channels)))
        if self._eof and not packets:
            raise EOFError("Truncated Neos75Helper frame" if buf else "Neos75Helper stream ended")
        return packets


class MacMediaSource:
    """Read normalized seconds from the helper: Apple Events per player, or the installed system source."""
    def run(self, stop, interval, publish):
        from . import system_media
        while not stop.is_set():
            system = system_media.enabled_dir()
            signature = _media_signature(system)
            args = ["media-watch", "--interval", str(interval)]
            if system is not None:
                args += ["--system-media", str(system)]
            stream = _JsonLines(*args)
            try:
                while not stop.is_set():
                    for row in stream.read(0.2):
                        publish(row if row.get("has_media") else None, row["status"])
                    if _media_signature(system_media.enabled_dir()) != signature:
                        break  # installed or removed while watching: restart with the new set
            finally:
                stream.close()
            if not stop.is_set():
                stop.wait(0.5)


def _media_signature(directory):
    """Changes whenever the optional system media source is installed, removed or replaced."""
    if directory is None:
        return None
    try:
        return (str(directory), directory.stat().st_mtime_ns)
    except OSError:
        return None
