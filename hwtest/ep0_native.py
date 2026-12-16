"""Windows-only sender for bench_ep0's isolated, watchdog-supervised worker."""
from __future__ import annotations

from collections.abc import Sequence
from contextlib import ExitStack
import ctypes
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading


def _build(directory: Path) -> Path:
    """Use an installed Windows compiler. Keep the DLL and linker outputs outside the checkout."""
    source = Path(__file__).with_suffix(".c").resolve()
    output = directory / "ep0_native.dll"
    compiler = shutil.which("clang") or shutil.which("gcc")
    if not compiler:
        raise RuntimeError("需要 Windows clang 和 Windows SDK，或 MinGW-w64 GCC")
    proc = subprocess.run([compiler, "-O2", "-shared", str(source), "-lhid", "-o", str(output)],
                          cwd=directory, capture_output=True, timeout=6, creationflags=subprocess.CREATE_NO_WINDOW)
    if proc.returncode:
        raise RuntimeError(proc.stderr.decode(errors="replace")[-2000:] or "编译 EP0 测速模块失败")
    return output


class NativeSender:
    """Borrow a WindowsTransport handle. The caller checks each report with PacketGuard before send()."""
    def __init__(self, handle: int, mode: str = "hidd", depth: int = 1, *, feature: bool = False,
                 feature_bytes: int | None = None):
        if mode not in ("hidd", "ioctl") or depth not in (1, 2, 4, 8) or (mode == "hidd" and depth != 1):
            raise ValueError("hidd 仅支持深度 1，ioctl 支持 1、2、4、8")
        if type(feature) is not bool:
            raise ValueError("feature 参数须为布尔值")
        if feature_bytes is None:
            feature_bytes = 1024 if feature else 64
        if type(feature_bytes) is not int or feature_bytes not in ((1024, 2048) if feature else (64,)):
            raise ValueError("Feature 仅支持 1024 或 2048 字节，Output 仅支持 64 字节")
        self._handle = handle
        self._depth = 0 if mode == "hidd" else depth
        self._blocks = feature_bytes // 64
        self._lock = threading.Lock()
        self._send = None

    def __enter__(self) -> NativeSender:
        if sys.platform != "win32":
            raise RuntimeError("原生 EP0 测速仅支持 Windows")
        from _ctypes import FreeLibrary
        with ExitStack() as stack:
            directory = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="neos75-ep0-")))
            dll = ctypes.CDLL(str(_build(directory)))
            stack.callback(FreeLibrary, dll._handle)
            entry = {1: "ep0_send", 16: "ep0_send_feature", 32: "ep0_send_feature_2048"}
            fn = getattr(dll, entry[self._blocks])
            u32, p64 = ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint64)
            fn.argtypes = [ctypes.c_void_p, ctypes.c_char_p, u32, u32, p64, p64, ctypes.POINTER(u32)]
            fn.restype = u32
            self._send = fn
            self._resources = stack.pop_all()
        return self

    def __exit__(self, *args):
        with self._lock:
            self._send = None
            self._resources.close()

    def send(self, reports: Sequence[bytes]) -> tuple[int, list[int]]:
        """Return elapsed ns and latency per HID request (1 Output block or 16/32 Feature blocks).

        On failure OSError.completed counts retired HID requests. Do not retry the batch.
        """
        with self._lock:
            if self._send is None:
                raise RuntimeError("原生测速模块未打开")
            items = tuple(reports)
            if not 1 <= len(items) <= 60000 or any(type(p) is not bytes or len(p) != 64 for p in items):
                raise ValueError("每批需要 1–60000 个 64 字节块")
            if len(items) % self._blocks:
                raise ValueError(f"每个 Feature 报告需要 {self._blocks} 个完整的 64 字节块")
            elapsed, completed = ctypes.c_uint64(), ctypes.c_uint32()
            latency = (ctypes.c_uint64 * (len(items) // self._blocks))()
            error = self._send(self._handle, b"".join(items), len(items), self._depth,
                               ctypes.byref(elapsed), latency, ctypes.byref(completed))
            if error:
                exc = ctypes.WinError(error)
                exc.completed = completed.value
                raise exc
            return elapsed.value, list(latency)
