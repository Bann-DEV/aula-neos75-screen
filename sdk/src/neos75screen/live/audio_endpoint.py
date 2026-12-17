"""System audio endpoint feed provider: default microphone mute, master volume, and output name.

Demand-driven polling (~1.0 s) runs on a dedicated daemon worker thread ONLY while subscribed and
enabled. Uses `pycaw` (Windows Core Audio MMDevice API) on Windows and prompt-free CoreAudio HAL
property queries on macOS.
"""
from __future__ import annotations

import contextlib
import math
import sys
import threading
import warnings
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from ._provider_util import finite_float as _finite_float
from .capabilities import FeedProvider

DEFAULT_POLL_INTERVAL_S = 1.0
MAX_OUTPUT_NAME_LEN = 80
_EMPTY_READING: dict[str, Any] = {"muted": None, "volume": None, "output": ""}


def _normalize_reading(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        return dict(_EMPTY_READING)
    muted = raw.get("muted") if isinstance(raw.get("muted"), bool) else None
    vol = _finite_float(raw.get("volume"))
    volume = max(0, min(100, int(round(vol)))) if vol is not None else None
    out_raw = raw.get("output")
    output = " ".join(out_raw.split())[:MAX_OUTPUT_NAME_LEN] if isinstance(out_raw, str) else ""
    return {"muted": muted, "volume": volume, "output": output}


# ---------------------------------------------------------------------------
# Windows backend: pycaw (MMDeviceEnumerator + IAudioEndpointVolume)
# ---------------------------------------------------------------------------

if sys.platform == "win32":
    _RPC_E_CHANGED_MODE = -2147417850  # 0x80010106

    def _load_pycaw() -> tuple[Any, ...]:
        import comtypes
        import comtypes.client

        # Keep comtypes purely in-memory so installed bundles never write into site-packages/comtypes/gen.
        comtypes.client.gen_dir = None
        from comtypes import CLSCTX_ALL, COMError
        from pycaw.pycaw import AudioUtilities, EDataFlow, ERole, IAudioEndpointVolume

        return comtypes, CLSCTX_ALL, COMError, AudioUtilities, EDataFlow, ERole, IAudioEndpointVolume

    class WindowsAudioEndpointSession:
        """COM session owning a pycaw `IMMDeviceEnumerator` on one thread (MTA)."""

        def __init__(self) -> None:
            self._co_init = False
            self._pycaw: tuple[Any, ...] | None = None
            self._enum: Any = None
            self._cached_out_id: str | None = None
            self._cached_out_name: str = ""

        def __enter__(self) -> WindowsAudioEndpointSession:
            self.open()
            return self

        def __exit__(self, *_exc: object) -> None:
            self.close()

        def open(self) -> None:
            self._pycaw = _load_pycaw()
            comtypes, _, _, audio_utils, *_ = self._pycaw
            try:
                comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
                self._co_init = True
            except OSError as exc:
                if getattr(exc, "winerror", None) != _RPC_E_CHANGED_MODE:
                    raise
            try:
                self._enum = audio_utils.GetDeviceEnumerator()
            except BaseException:
                self.close()
                raise

        def _get_default_endpoint(self, flow: int, roles: tuple[int, ...]) -> Any:
            if self._enum is None or self._pycaw is None:
                return None
            com_err = self._pycaw[2]
            for role in roles:
                with contextlib.suppress(com_err, OSError):
                    if (dev := self._enum.GetDefaultAudioEndpoint(flow, role)) is not None:
                        return dev
            return None

        def _activate_volume(self, dev: Any) -> Any:
            if dev is None or self._pycaw is None:
                return None
            _, clsctx_all, com_err, _, _, _, i_ep_vol = self._pycaw
            with contextlib.suppress(com_err, OSError):
                raw = dev.Activate(i_ep_vol._iid_, clsctx_all, None)
                return raw.QueryInterface(i_ep_vol) if raw is not None else None
            return None

        def _friendly_name(self, dev: Any) -> str:
            if dev is None or self._pycaw is None:
                return ""
            com_err, audio_utils = self._pycaw[2], self._pycaw[3]
            dev_id = ""
            with contextlib.suppress(com_err, OSError):
                dev_id = str(dev.GetId() or "")
            if dev_id and dev_id == self._cached_out_id:
                return self._cached_out_name
            name = ""
            with contextlib.suppress(com_err, OSError, AttributeError):
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    wrapped = audio_utils.CreateDevice(dev)
                if wrapped is not None and isinstance(wrapped.FriendlyName, str):
                    name = wrapped.FriendlyName.strip()
            if dev_id:
                self._cached_out_id, self._cached_out_name = dev_id, name
            return name

        def read(self) -> dict[str, Any]:
            if self._enum is None:
                self.open()
            assert self._pycaw is not None
            _, _, com_err, _, e_flow, e_role, _ = self._pycaw
            muted: bool | None = None
            volume: int | None = None
            output = ""

            cap_dev = self._get_default_endpoint(
                e_flow.eCapture.value, (e_role.eConsole.value, e_role.eCommunications.value, e_role.eMultimedia.value)
            )
            if (cap_vol := self._activate_volume(cap_dev)) is not None:
                with contextlib.suppress(com_err, OSError):
                    muted = bool(cap_vol.GetMute())

            ren_dev = self._get_default_endpoint(e_flow.eRender.value, (e_role.eConsole.value, e_role.eMultimedia.value))
            if ren_dev is not None:
                output = self._friendly_name(ren_dev)
                if (ren_vol := self._activate_volume(ren_dev)) is not None:
                    with contextlib.suppress(com_err, OSError, ValueError):
                        scalar = float(ren_vol.GetMasterVolumeLevelScalar())
                        if math.isfinite(scalar):
                            volume = max(0, min(100, int(round(scalar * 100.0))))

            return _normalize_reading({"muted": muted, "volume": volume, "output": output})

        def close(self) -> None:
            self._enum = self._cached_out_id = None
            self._cached_out_name = ""
            if self._co_init and self._pycaw is not None:
                self._co_init = False
                with contextlib.suppress(Exception):
                    self._pycaw[0].CoUninitialize()

    def read_windows_audio_endpoint() -> dict[str, Any]:
        with WindowsAudioEndpointSession() as session:
            return session.read()
else:
    class WindowsAudioEndpointSession:  # pragma: no cover - non-Windows stub
        def __enter__(self) -> WindowsAudioEndpointSession:
            return self

        def __exit__(self, *_exc: object) -> None:
            pass

        def read(self) -> dict[str, Any]:
            return dict(_EMPTY_READING)

        def close(self) -> None:
            pass

    def read_windows_audio_endpoint() -> dict[str, Any]:  # pragma: no cover - non-Windows stub
        return dict(_EMPTY_READING)


# ---------------------------------------------------------------------------
# macOS backend: prompt-free CoreAudio HAL property queries via ctypes
# ---------------------------------------------------------------------------

def _fourcc(code: str) -> int:
    b = code.encode("ascii")
    return (b[0] << 24) | (b[1] << 16) | (b[2] << 8) | b[3]


def read_macos_audio_endpoint() -> dict[str, Any]:
    """Read default output name, output volume %, and input mute via CoreAudio HAL (prompt-free)."""
    if sys.platform != "darwin":
        return dict(_EMPTY_READING)
    try:
        import ctypes
        from ctypes import CDLL, POINTER, Structure, byref, c_bool, c_char_p, c_float, c_int32, c_long, c_uint32, c_void_p

        class _Addr(Structure):
            _fields_ = [("mSelector", c_uint32), ("mScope", c_uint32), ("mElement", c_uint32)]

        ca = CDLL("/System/Library/Frameworks/CoreAudio.framework/CoreAudio")
        cf = CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        ca.AudioObjectHasProperty.argtypes, ca.AudioObjectHasProperty.restype = [c_uint32, POINTER(_Addr)], c_bool
        ca.AudioObjectGetPropertyData.argtypes = [c_uint32, POINTER(_Addr), c_uint32, c_void_p, POINTER(c_uint32), c_void_p]
        ca.AudioObjectGetPropertyData.restype = c_int32
        cf.CFStringGetCString.argtypes, cf.CFStringGetCString.restype = [c_void_p, c_char_p, c_long, c_uint32], c_bool
        cf.CFRelease.argtypes, cf.CFRelease.restype = [c_void_p], None

        scope_glob, scope_in, scope_out = _fourcc("glob"), _fourcc("inpt"), _fourcc("outp")

        def read_prop(obj: int, sel: str, scope: int, ctype: Any, elem: int = 0, has_fn=ca.AudioObjectHasProperty, get_fn=ca.AudioObjectGetPropertyData) -> Any:
            addr = _Addr(_fourcc(sel), scope, elem)
            if not has_fn(obj, byref(addr)):
                return None
            val = ctype()
            sz = c_uint32(ctypes.sizeof(val))
            return val.value if get_fn(obj, byref(addr), 0, None, byref(sz), byref(val)) == 0 else None

        muted: bool | None = None
        volume: int | None = None
        output = ""

        if in_dev := read_prop(1, "dIn ", scope_glob, c_uint32):
            for elem in (0, 1):
                if (m := read_prop(in_dev, "mute", scope_in, c_uint32, elem)) is not None:
                    muted = bool(m)
                    break

        if out_dev := read_prop(1, "dOut", scope_glob, c_uint32):
            if ref_val := read_prop(out_dev, "lnam", scope_glob, c_void_p):
                try:
                    buf = ctypes.create_string_buffer(512)
                    if cf.CFStringGetCString(c_void_p(ref_val), buf, len(buf), 0x08000100):
                        output = buf.value.decode("utf-8", errors="replace").strip()
                finally:
                    cf.CFRelease(c_void_p(ref_val))

            vol_scalar: float | None = None
            with contextlib.suppress(Exception):
                at = CDLL("/System/Library/Frameworks/AudioToolbox.framework/AudioToolbox")
                at.AudioHardwareServiceHasProperty.argtypes, at.AudioHardwareServiceHasProperty.restype = [c_uint32, POINTER(_Addr)], c_bool
                at.AudioHardwareServiceGetPropertyData.argtypes = [c_uint32, POINTER(_Addr), c_uint32, c_void_p, POINTER(c_uint32), c_void_p]
                at.AudioHardwareServiceGetPropertyData.restype = c_int32
                v = read_prop(out_dev, "vmvc", scope_out, c_float, 0, at.AudioHardwareServiceHasProperty, at.AudioHardwareServiceGetPropertyData)
                vol_scalar = _finite_float(v)
            for sel, elem in (("vmvc", 0), ("volm", 0)):
                if vol_scalar is None:
                    vol_scalar = _finite_float(read_prop(out_dev, sel, scope_out, c_float, elem))
            if vol_scalar is None:
                chs = [v for e in (1, 2) if (v := _finite_float(read_prop(out_dev, "volm", scope_out, c_float, e))) is not None]
                vol_scalar = (sum(chs) / len(chs)) if chs else None
            if vol_scalar is not None:
                volume = max(0, min(100, int(round(vol_scalar * 100.0))))

        return _normalize_reading({"muted": muted, "volume": volume, "output": output})
    except Exception:  # noqa: BLE001
        return dict(_EMPTY_READING)


def read_system_audio_endpoint() -> dict[str, Any]:
    if sys.platform == "win32":
        return read_windows_audio_endpoint()
    if sys.platform == "darwin":
        return read_macos_audio_endpoint()
    return dict(_EMPTY_READING)


# ---------------------------------------------------------------------------
# FeedProvider implementation
# ---------------------------------------------------------------------------

class AudioEndpointProvider(FeedProvider):
    """Publishes `audio` (`{muted, volume, output}`) while subscribed and enabled."""

    name = "audio"
    title = "系统音频状态"
    description = "读取系统默认麦克风静音状态、主音量和输出设备名称。"
    topic_prefix = "audio"
    exact_topic = True
    opt_in = False
    privacy_sensitive = False

    def __init__(
        self,
        hub: Any,
        *,
        cache_root: Path | None = None,
        log: Callable[[str], None] | None = None,
        interval: float = DEFAULT_POLL_INTERVAL_S,
        reader: Callable[[], Mapping[str, Any]] | None = None,
    ) -> None:
        super().__init__(hub, cache_root=cache_root, log=log)
        self._interval = max(0.05, float(interval))
        self._custom_reader = reader
        self._closed = False
        self._stop_worker: threading.Event | None = None
        self._wake = threading.Event()
        self._poll_done = threading.Event()
        self._thread: threading.Thread | None = None

    def _apply_worker_state(self, want_run: bool, clear_state: str | None = None) -> None:
        if want_run:
            self._ensure_polling()
        else:
            self._stop_polling()
        if clear_state is not None:
            self.hub.clear_provider(self.topic_prefix, state=clear_state)

    def configure(self, config: Mapping[str, Any]) -> None:
        validated = self.validate_config(config)
        with self._lock:
            self._config = validated
            enabled = self._is_enabled_locked()
            want_run = enabled and bool(self._active_keys) and not self._closed
            if not enabled:
                self._error, self._state = None, "disabled"
            elif not want_run:
                self._state = "idle"
        self._apply_worker_state(want_run, clear_state=None if enabled else "disabled")

    def sync_cycle_topics(self, cycle_keys: set[str]) -> None:
        clear_state: str | None = None
        with self._lock:
            enabled, _, matched = self._sync_cycle_locked(cycle_keys)
            want_run = enabled and bool(self._active_keys) and not self._closed
            if enabled and not matched:
                self._error, clear_state = None, "empty"
        self._apply_worker_state(want_run, clear_state=clear_state)

    def sync_subscriptions(self, active_keys: set[str]) -> None:
        with self._lock:
            enabled, _, matched = self._sync_active_locked(active_keys, keep_when_disabled=True)
            want_run = enabled and bool(matched) and not self._closed
        self._apply_worker_state(want_run)

    def refresh(self) -> None:
        with self._lock:
            if not self._is_enabled_locked() or self._closed:
                return
            running = self._thread is not None and self._thread.is_alive()
            if running:
                self._poll_done.clear()
                self._wake.set()
        if running:
            self._poll_done.wait(timeout=2.0)
            return
        self._poll_once(self._custom_reader or read_system_audio_endpoint)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._active_keys.clear()
        self._stop_polling()

    def _ensure_polling(self) -> None:
        with self._lock:
            if self._closed or not self._is_enabled_locked() or not self._active_keys:
                return
            if self._thread is not None and self._thread.is_alive():
                self._wake.set()
                return
            stop_ev, wake_ev = threading.Event(), threading.Event()
            self._stop_worker, self._wake = stop_ev, wake_ev
            self._thread = threading.Thread(target=self._run, args=(stop_ev, wake_ev), name="neos75-audio-endpoint", daemon=True)
            self._thread.start()

    def _stop_polling(self) -> None:
        with self._lock:
            thread, stop_ev, wake_ev = self._thread, self._stop_worker, self._wake
            self._thread = self._stop_worker = None
            if stop_ev is not None:
                stop_ev.set()
            wake_ev.set()
        if thread is not None and thread is not threading.current_thread() and thread.is_alive():
            thread.join(timeout=2.0)

    def _poll_once(self, read_fn: Callable[[], Mapping[str, Any]]) -> None:
        try:
            reading = _normalize_reading(read_fn())
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self._error = str(exc)
                if self._is_enabled_locked():
                    self._state = "error"
            self.log(f"audio endpoint read failed: {exc}")
            return
        with self._lock:
            if not self._is_enabled_locked() or self._closed:
                return
            self._error, self._state = None, "ready"
        self.hub.publish_provider(self.topic_prefix, reading, state="ready")

    def _run(self, stop_ev: threading.Event, wake_ev: threading.Event) -> None:
        session: WindowsAudioEndpointSession | None = None
        if self._custom_reader is not None:
            read_fn: Callable[[], Mapping[str, Any]] = self._custom_reader
        elif sys.platform == "win32":
            session = WindowsAudioEndpointSession()
            try:
                session.open()
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    self._error = str(exc)
                    if self._is_enabled_locked():
                        self._state = "error"
                self.log(f"audio endpoint COM init failed: {exc}")
                self._poll_done.set()
                return
            read_fn = session.read
        elif sys.platform == "darwin":
            read_fn = read_macos_audio_endpoint
        else:
            read_fn = lambda: dict(_EMPTY_READING)

        try:
            while not stop_ev.is_set():
                self._poll_once(read_fn)
                self._poll_done.set()
                if wake_ev.wait(timeout=self._interval):
                    wake_ev.clear()
        finally:
            self._poll_done.set()
            if session is not None:
                session.close()


def apply(ctx):
    return ctx.create(AudioEndpointProvider)
