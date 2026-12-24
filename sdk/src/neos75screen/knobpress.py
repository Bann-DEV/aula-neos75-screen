"""Knob input captured on the PC (Windows).

The Neos75 has two knobs (verified on hardware 2026-11-07, wired, keyboard 1EA7:4884; 2.4G receiver 6D66:8572
2026-11-09):

    knob     turn                                           press
    screen   goes to the screen MCU only (page switching)   PC: Calculator (VK_LAUNCH_APP2)
    volume   PC: Volume Up / Volume Down                    PC: Mute (VK_VOLUME_MUTE)

Aula Hub cannot remap them. Screen-knob turns never reach the PC; the patched screen firmware reports them
(proto 2). Everything else arrives as media keys, which this module can take over.

A low-level keyboard hook cannot tell devices apart, so this also registers Raw Input for consumer controls:
Windows delivers each consumer report (with the sending device) to this thread just before it calls the
hook for the key that report produced, so the hook knows the source. Only keys from the Neos75 keyboard are
handled; a mouse's or another keyboard's media keys always pass. If the source is not known, the key passes.

On the Neos75 keyboard the volume knob and the Fn+key volume shortcuts send identical reports through the
same interface. They differ in how long the key is held: a knob step is released within about 1 ms, a key
press after tens of milliseconds. A volume key-down is therefore held back; a release within `tap_ms` is a
knob step (reported, not passed on), a later release is a key press and is replayed to Windows unchanged (so
Fn volume still works, taking effect on release). Mute cannot be told apart that way: while the volume
knob's press is taken over, an Fn+key Mute shortcut on the same keyboard (if it has one) is taken too.

Only Volume Up/Down, Mute and Calculator are examined for knob control; no other key's code or character is
looked at or recorded. An optional opt-in keyless pulse callback may be notified on non-injected key-down
events with zero arguments (strictly no virtual-key code, scan code, flags, or text).

For wired sleep, `on_activity` is a second keyless pulse: Raw Input is also registered for the standard
keyboard collection (usage page 0x01 / usage 0x06) and every report whose device path names the wired
Neos75 (VID 1EA7 / PID 4884) pulses it. Only the report header's device handle is read -- never the
RAWKEYBOARD payload (no make code, virtual key, or flags), so no key identity exists to record.
Consumer-control reports from the same wired device pulse it too (volume knob, Fn media keys).
"""
from __future__ import annotations

import ctypes
import re
import sys
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass

VK_VOLUME_MUTE = 0xAD
VK_VOLUME_DOWN = 0xAE
VK_VOLUME_UP = 0xAF
VK_LAUNCH_APP2 = 0xB7
USAGE_MUTE = 0x00E2
USAGE_VOLUME_UP = 0x00E9
USAGE_VOLUME_DOWN = 0x00EA
USAGE_CALCULATOR = 0x0192
USAGE_FOR_VK = {VK_VOLUME_UP: USAGE_VOLUME_UP, VK_VOLUME_DOWN: USAGE_VOLUME_DOWN, VK_VOLUME_MUTE: USAGE_MUTE,
                VK_LAUNCH_APP2: USAGE_CALCULATOR}
_HANDLED_VKS = frozenset(USAGE_FOR_VK)
_VID_PID_RE = re.compile(r"VID_([0-9A-F]{4})&PID_([0-9A-F]{4})", re.IGNORECASE)
SCREEN, VOLUME = "screen", "volume"
PRESS, RELEASE = 0, 2                   # event values besides the +1 / -1 steps
# Neos75 keyboard wired, and its 2.4G receiver (verified 2026-11-09: same reports, a volume step <1 ms).
# Bluetooth not verified.
DEFAULT_DEVICES = ((0x1EA7, 0x4884), (0x6D66, 0x8572))
WIRED_DEVICE = (0x1EA7, 0x4884)        # wired sleep activity counts this device only, not the receiver
DEFAULT_TAP_MS = 25
REPLAY_MARK = 0x4E3735                  # dwExtraInfo of keys this module replays ('N75')
_KEYDOWN = (0x0100, 0x0104)
_KEYUP = (0x0101, 0x0105)
LLKHF_LOWER_IL_INJECTED = 0x02
LLKHF_INJECTED = 0x10
_LLKHF_ANY_INJECTED = LLKHF_INJECTED | LLKHF_LOWER_IL_INJECTED

_PULSE_LOCK = threading.Lock()
_key_pulse_callback: Callable[[], None] | None = None
_ACTIVE_PULSE_HOOKS = 0


def should_emit_key_pulse(message: int, flags: int) -> bool:
    """True only for non-injected physical key-down messages. Never inspects key codes or characters."""
    return message in _KEYDOWN and (flags & _LLKHF_ANY_INJECTED) == 0


def set_key_pulse_callback(callback: Callable[[], None] | None) -> None:
    """Register or clear the optional parameterless key-down pulse callback (zero key data)."""
    global _key_pulse_callback
    with _PULSE_LOCK:
        _key_pulse_callback = callback


def get_key_pulse_callback() -> Callable[[], None] | None:
    """Return the currently registered global key-down pulse callback, if any."""
    with _PULSE_LOCK:
        return _key_pulse_callback


def platform_hook_factory():
    """Select the service's input backend without loading macOS frameworks on Windows."""
    if sys.platform == "darwin":
        from .knob_mac import MacKnobInputHook
        return MacKnobInputHook
    return KnobInputHook


def device_matches(name: str, devices: Iterable[tuple[int, int]]) -> bool:
    """True if a Raw Input device path names one of the (vid, pid) pairs."""
    m = _VID_PID_RE.search(name)
    return bool(m) and (int(m.group(1), 16), int(m.group(2), 16)) in set(devices)


def wired_device_matches(name: str) -> bool:
    """True if a Raw Input device path names the wired Neos75 keyboard (activity sensing)."""
    return device_matches(name, (WIRED_DEVICE,))


def consumer_usage(report: bytes) -> int | None:
    """First consumer usage in a report laid out as report ID + 16-bit usages (both observed devices)."""
    if len(report) < 3:
        return None
    return report[1] | report[2] << 8


@dataclass
class Decision:
    event: tuple[str, int] | None = None       # (knob, +1 / -1 step, 0 press, 2 release), None nothing
    swallow: bool = False                      # keep the key from Windows
    replay: tuple[tuple[int, bool], ...] = ()  # (vk, keyup) to send to Windows afterwards


@dataclass
class TriggerDecision:
    trigger: str | None = None                 # matched trigger ID (e.g. "screen:primary") to dispatch
    swallow: bool = False                      # keep the key from Windows


class TriggerKeyFilter:
    """Decides, per hook message, whether a non-injected allowlisted key from Neos75 triggers a screen action.

    Pure logic (no Win32 calls): swallows matching Neos75 key-downs/key-ups, debounces key-repeat (one
    event per physical press unless the trigger is in `repeatable`), lets other keyboards and injected keys
    pass untouched, and ensures any swallowed key-down always swallows its matching key-up even if the
    active trigger map changes mid-press.
    """

    def __init__(self, repeatable: Iterable[str] = ()) -> None:
        self._repeatable = frozenset(repeatable)
        self._down: dict[int, str] = {}

    @property
    def held_vks(self) -> frozenset[int]:
        return frozenset(self._down)

    def reset(self) -> None:
        self._down.clear()

    def handle(
        self,
        vk: int,
        message: int,
        active_triggers: Mapping[int, str],
        *,
        from_neos: bool,
        injected: bool = False,
    ) -> TriggerDecision:
        if injected:
            return TriggerDecision()
        down, up = message in _KEYDOWN, message in _KEYUP
        if up:
            if vk in self._down:
                self._down.pop(vk, None)
                return TriggerDecision(swallow=True)
            if from_neos and vk in active_triggers:
                return TriggerDecision(swallow=True)
            return TriggerDecision()
        if not down or not from_neos:
            return TriggerDecision()
        trigger = active_triggers.get(vk)
        if trigger is None:
            return TriggerDecision()
        if vk in self._down:
            if trigger in self._repeatable:
                return TriggerDecision(trigger=trigger, swallow=True)
            return TriggerDecision(swallow=True)
        self._down[vk] = trigger
        return TriggerDecision(trigger=trigger, swallow=True)


class KnobKeyFilter:
    """Decides, per hook message, what a media key from the Neos75 keyboard means. Pure logic."""

    def __init__(self, screen_press: bool = True, block_screen_press: bool = True, volume_turns: bool = False,
                 volume_press: bool = False, tap_ms: int = DEFAULT_TAP_MS, releases: bool = False) -> None:
        self.releases = releases            # also report the release of a press (RELEASE)
        self.screen_press, self.block_screen_press = screen_press, block_screen_press
        self.volume_turns, self.volume_press, self.tap_ms = volume_turns, volume_press, tap_ms
        self._held: dict[int, int] = {}     # volume vk -> key-down time (ms), held back, undecided
        self._passing: set[int] = set()     # volume vk held long enough to be a key: let it through
        self._down: set[int] = set()        # press keys currently down (one event per physical press)

    def _press(self, vk: int, down: bool, up: bool, knob: str, swallow: bool) -> Decision:
        event = None
        if down and vk not in self._down:
            event = (knob, PRESS)
        if down:
            self._down.add(vk)
        elif up:
            if vk in self._down and self.releases:
                event = (knob, RELEASE)
            self._down.discard(vk)
        return Decision(event, swallow)

    def handle(self, vk: int, message: int, time_ms: int, from_knob: bool, replayed: bool = False) -> Decision:
        if replayed or not from_knob:
            return Decision()
        down, up = message in _KEYDOWN, message in _KEYUP
        if vk == VK_LAUNCH_APP2:
            return self._press(vk, down, up, SCREEN, self.block_screen_press) if self.screen_press else Decision()
        if vk == VK_VOLUME_MUTE:
            return self._press(vk, down, up, VOLUME, True) if self.volume_press else Decision()
        if vk not in (VK_VOLUME_UP, VK_VOLUME_DOWN) or not self.volume_turns:
            return Decision()
        if down:
            if vk in self._passing:
                return Decision()
            if vk in self._held:  # a repeat while held: a key, not the knob; hand over the held key-down
                del self._held[vk]
                self._passing.add(vk)
                return Decision(swallow=True, replay=((vk, False),))
            self._held[vk] = time_ms
            return Decision(swallow=True)
        if up:
            if vk in self._passing:
                self._passing.discard(vk)
                return Decision()
            start = self._held.pop(vk, None)
            if start is None:
                return Decision()
            if (time_ms - start) & 0xFFFFFFFF <= self.tap_ms:
                return Decision((VOLUME, 1 if vk == VK_VOLUME_UP else -1), True)
            return Decision(swallow=True, replay=((vk, False), (vk, True)))
        return Decision()


class KnobInputHook:
    """WH_KEYBOARD_LL hook plus Raw Input on one thread with a message loop. `on_event(knob, direction)` is
    called on that thread and must return quickly (Windows drops slow hooks)."""

    def __init__(self, on_event: Callable[[str, int], None], screen_press: bool = True,
                 block_screen_press: bool = True, volume_turns: bool = False, volume_press: bool = False,
                 devices: Iterable[tuple[int, int]] = DEFAULT_DEVICES, tap_ms: int = DEFAULT_TAP_MS,
                 trace: Callable[[dict], None] | None = None, releases: bool = False,
                 on_key_pulse: Callable[[], None] | None = None,
                 trigger_resolver: Callable[[], Mapping[int, str]] | None = None,
                 on_trigger: Callable[[str], None] | None = None,
                 activity: bool = False,
                 on_activity: Callable[[], None] | None = None) -> None:
        if sys.platform != "win32":
            raise OSError("knob capture on the PC needs Windows")
        self._trace = trace  # diagnostics: consumer reports and the handled keys only
        self._filter = KnobKeyFilter(screen_press, block_screen_press, volume_turns, volume_press, tap_ms, releases)
        self._trigger_filter = TriggerKeyFilter()
        self._devices = tuple(devices)
        self._on_event = on_event
        self._on_key_pulse = on_key_pulse
        self._trigger_resolver = trigger_resolver
        self._on_trigger = on_trigger
        self._activity = activity
        self._on_activity = on_activity
        self._thread: threading.Thread | None = None
        self._thread_id = 0
        self._ready = threading.Event()
        self._error: BaseException | None = None

    def set_key_pulse_callback(self, callback: Callable[[], None] | None) -> None:
        """Set or clear an instance-level parameterless key-down pulse callback."""
        self._on_key_pulse = callback

    @property
    def running(self) -> bool:
        thread = self._thread
        return self._ready.is_set() and not self._error and thread is not None and thread.is_alive()

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="neos75-knob-input", daemon=True)
        self._thread.start()
        self._ready.wait(5)
        if self._error is not None:
            self._thread = None
            raise self._error

    def stop(self) -> None:
        thread = self._thread
        if thread is None:
            return
        self._thread = None
        if self._thread_id:
            ctypes.WinDLL("user32").PostThreadMessageW(self._thread_id, 0x0012, 0, 0)  # WM_QUIT
        thread.join(2)

    def _run(self) -> None:  # noqa: C901 - one Win32 setup, kept together
        import ctypes.wintypes as w

        lresult = ctypes.c_ssize_t
        hookproc = ctypes.WINFUNCTYPE(lresult, ctypes.c_int, w.WPARAM, w.LPARAM)
        wndproc_t = ctypes.WINFUNCTYPE(lresult, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
        wm_input, wm_replay = 0x00FF, 0x8000 + 0x4E

        class KbdLLHookStruct(ctypes.Structure):
            _fields_ = [("vkCode", w.DWORD), ("scanCode", w.DWORD), ("flags", w.DWORD), ("time", w.DWORD),
                        ("dwExtraInfo", ctypes.c_size_t)]

        class RawInputDevice(ctypes.Structure):
            _fields_ = [("usUsagePage", w.USHORT), ("usUsage", w.USHORT), ("dwFlags", w.DWORD),
                        ("hwndTarget", w.HWND)]

        class RawInputHeader(ctypes.Structure):
            _fields_ = [("dwType", w.DWORD), ("dwSize", w.DWORD), ("hDevice", w.HANDLE), ("wParam", w.WPARAM)]

        class WndClass(ctypes.Structure):
            _fields_ = [("style", w.UINT), ("lpfnWndProc", wndproc_t), ("cbClsExtra", ctypes.c_int),
                        ("cbWndExtra", ctypes.c_int), ("hInstance", w.HINSTANCE), ("hIcon", w.HICON),
                        ("hCursor", w.HANDLE), ("hbrBackground", w.HBRUSH), ("lpszMenuName", w.LPCWSTR),
                        ("lpszClassName", w.LPCWSTR)]

        class KeybdInput(ctypes.Structure):
            _fields_ = [("wVk", w.WORD), ("wScan", w.WORD), ("dwFlags", w.DWORD), ("time", w.DWORD),
                        ("dwExtraInfo", ctypes.c_size_t)]

        class MouseInput(ctypes.Structure):
            _fields_ = [("dx", w.LONG), ("dy", w.LONG), ("mouseData", w.DWORD), ("dwFlags", w.DWORD),
                        ("time", w.DWORD), ("dwExtraInfo", ctypes.c_size_t)]

        class InputUnion(ctypes.Union):
            _fields_ = [("ki", KeybdInput), ("mi", MouseInput)]

        class Input(ctypes.Structure):
            _fields_ = [("type", w.DWORD), ("u", InputUnion)]

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        user32.SetWindowsHookExW.restype = w.HHOOK
        user32.SetWindowsHookExW.argtypes = (ctypes.c_int, hookproc, w.HINSTANCE, w.DWORD)
        user32.CallNextHookEx.restype = lresult
        user32.CallNextHookEx.argtypes = (w.HHOOK, ctypes.c_int, w.WPARAM, w.LPARAM)
        user32.UnhookWindowsHookEx.argtypes = (w.HHOOK,)
        user32.DefWindowProcW.restype = lresult
        user32.DefWindowProcW.argtypes = (w.HWND, w.UINT, w.WPARAM, w.LPARAM)
        user32.RegisterClassW.argtypes = (ctypes.POINTER(WndClass),)
        user32.CreateWindowExW.restype = w.HWND
        user32.CreateWindowExW.argtypes = (w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD, ctypes.c_int, ctypes.c_int,
                                           ctypes.c_int, ctypes.c_int, w.HWND, w.HMENU, w.HINSTANCE, w.LPVOID)
        user32.DestroyWindow.argtypes = (w.HWND,)
        user32.RegisterRawInputDevices.argtypes = (ctypes.POINTER(RawInputDevice), w.UINT, w.UINT)
        user32.GetRawInputData.restype = w.UINT
        user32.GetRawInputData.argtypes = (w.HANDLE, w.UINT, w.LPVOID, ctypes.POINTER(w.UINT), w.UINT)
        user32.GetRawInputDeviceInfoW.restype = w.UINT
        user32.GetRawInputDeviceInfoW.argtypes = (w.HANDLE, w.UINT, w.LPVOID, ctypes.POINTER(w.UINT))
        user32.GetMessageW.argtypes = (ctypes.POINTER(w.MSG), w.HWND, w.UINT, w.UINT)
        user32.PeekMessageW.restype = w.BOOL
        user32.PeekMessageW.argtypes = (ctypes.POINTER(w.MSG), w.HWND, w.UINT, w.UINT, w.UINT)
        user32.DispatchMessageW.argtypes = (ctypes.POINTER(w.MSG),)
        user32.PostThreadMessageW.argtypes = (w.DWORD, w.UINT, w.WPARAM, w.LPARAM)
        user32.SendInput.argtypes = (w.UINT, ctypes.POINTER(Input), ctypes.c_int)
        kernel32.GetModuleHandleW.restype = w.HMODULE
        kernel32.GetModuleHandleW.argtypes = (w.LPCWSTR,)

        knob_device: dict[int, bool] = {}
        wired_device: dict[int, bool] = {}
        last = {"knob": False, "usage": None}  # the consumer report Windows delivered most recently
        last_kbd = {"neos": False}  # device-match bit only from standard keyboard Raw Input (never stores VKs/text)
        pending_replay: list[tuple[int, bool]] = []
        peek_msg = w.MSG()
        listen_kbd = self._trigger_resolver is not None or self._activity

        def is_knob_device(handle: int) -> bool:
            if handle not in knob_device:
                size = w.UINT(0)
                user32.GetRawInputDeviceInfoW(handle, 0x20000007, None, ctypes.byref(size))  # RIDI_DEVICENAME
                buf = ctypes.create_unicode_buffer(size.value + 1)
                user32.GetRawInputDeviceInfoW(handle, 0x20000007, buf, ctypes.byref(size))
                knob_device[handle] = device_matches(buf.value, self._devices)
            return knob_device[handle]

        def is_wired_device(handle: int) -> bool:
            if handle not in wired_device:
                size = w.UINT(0)
                user32.GetRawInputDeviceInfoW(handle, 0x20000007, None, ctypes.byref(size))  # RIDI_DEVICENAME
                buf = ctypes.create_unicode_buffer(size.value + 1)
                user32.GetRawInputDeviceInfoW(handle, 0x20000007, buf, ctypes.byref(size))
                wired_device[handle] = wired_device_matches(buf.value)
            return wired_device[handle]

        def pulse_activity() -> None:
            if self._on_activity is not None:
                try:
                    self._on_activity()
                except Exception:  # noqa: BLE001 - never let a callback break input handling
                    pass

        @wndproc_t
        def wndproc(hwnd, msg, wparam, lparam):  # noqa: ANN001, ANN202
            if msg == wm_input:
                header_size = ctypes.sizeof(RawInputHeader)
                size = w.UINT(0)
                user32.GetRawInputData(lparam, 0x10000003, None, ctypes.byref(size), header_size)  # RID_INPUT
                buf = (ctypes.c_ubyte * max(size.value, header_size))()
                if user32.GetRawInputData(lparam, 0x10000003, buf, ctypes.byref(size), header_size) != 0xFFFFFFFF:
                    header = RawInputHeader.from_buffer(buf)
                    if header.dwType == 2 and size.value >= header_size + 8:  # RIM_TYPEHID
                        hid_size = int.from_bytes(bytes(buf[header_size:header_size + 4]), "little")
                        report = bytes(buf[header_size + 8:header_size + 8 + hid_size])
                        last["knob"] = is_knob_device(header.hDevice)
                        last["usage"] = consumer_usage(report)
                        if self._activity and is_wired_device(header.hDevice):
                            pulse_activity()  # volume knob / Fn media keys on the wired keyboard
                        if self._trace:
                            self._trace({"kind": "raw", "knob": last["knob"], "usage": last["usage"]})
                    elif header.dwType == 1 and listen_kbd:  # RIM_TYPEKEYBOARD: device identity only, zero key data
                        last_kbd["neos"] = is_knob_device(header.hDevice)
                        if self._activity and is_wired_device(header.hDevice):
                            # Header only: the RAWKEYBOARD payload is never read. Key-up and
                            # auto-repeat reports pulse too, so a held key keeps the timer alive.
                            pulse_activity()
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        hook = None

        @hookproc
        def proc(code: int, wparam: int, lparam: int) -> int:
            if code == 0 and lparam:  # HC_ACTION; read vkCode (offset 0) before constructing a Structure wrapper
                pulse_cb = self._on_key_pulse
                if pulse_cb is None and _ACTIVE_PULSE_HOOKS == 0:
                    pulse_cb = _key_pulse_callback
                if pulse_cb is not None:
                    flags = ctypes.c_uint32.from_address(lparam + 8).value
                    if should_emit_key_pulse(wparam, flags):
                        try:
                            pulse_cb()
                        except Exception:  # noqa: BLE001 - never let a callback break the system-wide hook
                            pass
                vk = ctypes.c_uint32.from_address(lparam).value
                handled_by_knob = False
                consumer_from_knob: bool | None = None
                if vk in _HANDLED_VKS:
                    info = KbdLLHookStruct.from_address(lparam)
                    down = wparam in _KEYDOWN
                    expected = USAGE_FOR_VK[vk] if down else 0
                    from_knob = bool(last["knob"]) and last["usage"] == expected
                    consumer_from_knob = from_knob
                    last["knob"], last["usage"] = False, None  # one consumer report explains one key
                    decision = self._filter.handle(vk, wparam, info.time, from_knob,
                                                   replayed=info.dwExtraInfo == REPLAY_MARK)
                    if self._trace:
                        self._trace({"kind": "key", "vk": vk, "down": down, "from_knob": from_knob,
                                     "replayed": info.dwExtraInfo == REPLAY_MARK, "event": decision.event,
                                     "swallow": decision.swallow, "replay": decision.replay})
                    if decision.event is not None:
                        handled_by_knob = True
                        try:
                            self._on_event(*decision.event)
                        except Exception:  # noqa: BLE001 - never let a callback break the system-wide hook
                            pass
                    if decision.replay:
                        handled_by_knob = True
                        pending_replay.extend(decision.replay)
                        user32.PostThreadMessageW(self._thread_id, wm_replay, 0, 0)
                    if decision.swallow:
                        return 1
                if not handled_by_knob and self._trigger_resolver is not None:
                    active_triggers = self._trigger_resolver()
                    if vk in active_triggers or vk in self._trigger_filter.held_vks:
                        info = KbdLLHookStruct.from_address(lparam)
                        injected = bool(info.flags & _LLKHF_ANY_INJECTED) or info.dwExtraInfo == REPLAY_MARK
                        if not injected:
                            if hwnd:
                                while user32.PeekMessageW(ctypes.byref(peek_msg), hwnd, wm_input, wm_input, 0x0003):
                                    user32.DispatchMessageW(ctypes.byref(peek_msg))
                            from_neos = bool(last_kbd["neos"])
                            tdec = self._trigger_filter.handle(vk, wparam, active_triggers,
                                                               from_neos=from_neos, injected=False)
                            if tdec.trigger is not None and self._on_trigger is not None:
                                try:
                                    self._on_trigger(tdec.trigger)
                                except Exception:  # noqa: BLE001 - never let a callback break the system-wide hook
                                    pass
                            if tdec.swallow:
                                return 1
            return user32.CallNextHookEx(hook, code, wparam, lparam)

        def replay() -> None:
            keys = list(pending_replay)
            pending_replay.clear()
            if not keys:
                return
            inputs = (Input * len(keys))()
            for i, (vk, keyup) in enumerate(keys):
                inputs[i].type = 1  # INPUT_KEYBOARD
                inputs[i].u.ki = KeybdInput(vk, 0, 0x0001 | (0x0002 if keyup else 0), 0, REPLAY_MARK)
            user32.SendInput(len(keys), inputs, ctypes.sizeof(Input))

        hwnd = None
        try:
            self._thread_id = kernel32.GetCurrentThreadId()
            hinstance = kernel32.GetModuleHandleW(None)
            cls = WndClass(lpfnWndProc=wndproc, hInstance=hinstance, lpszClassName=f"neos75_knob_{id(self)}")
            if not user32.RegisterClassW(ctypes.byref(cls)):
                raise ctypes.WinError(ctypes.get_last_error())
            hwnd = user32.CreateWindowExW(0, cls.lpszClassName, None, 0, 0, 0, 0, 0, w.HWND(-3), None,
                                          hinstance, None)  # HWND_MESSAGE
            if not hwnd:
                raise ctypes.WinError(ctypes.get_last_error())
            raw_devices = [RawInputDevice(0x0C, 0x01, 0x00000100, hwnd)]  # consumer control, RIDEV_INPUTSINK
            if listen_kbd:
                raw_devices.append(RawInputDevice(0x01, 0x06, 0x00000100, hwnd))  # standard keyboard, device ID only
            dev_array = (RawInputDevice * len(raw_devices))(*raw_devices)
            if not user32.RegisterRawInputDevices(dev_array, len(raw_devices), ctypes.sizeof(RawInputDevice)):
                raise ctypes.WinError(ctypes.get_last_error())
            hook = user32.SetWindowsHookExW(13, proc, hinstance, 0)  # WH_KEYBOARD_LL
            if not hook:
                raise ctypes.WinError(ctypes.get_last_error())
        except BaseException as exc:  # noqa: BLE001 - reported to start()
            self._error = exc
            if hwnd:
                user32.DestroyWindow(hwnd)
            self._ready.set()
            return
        self._ready.set()
        msg = w.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if not msg.hWnd and msg.message == wm_replay:
                    replay()
                else:
                    user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            self._trigger_filter.reset()
            user32.UnhookWindowsHookEx(hook)
            removes = [RawInputDevice(0x0C, 0x01, 0x00000001, None)]  # RIDEV_REMOVE
            if listen_kbd:
                removes.append(RawInputDevice(0x01, 0x06, 0x00000001, None))
            rem_array = (RawInputDevice * len(removes))(*removes)
            user32.RegisterRawInputDevices(rem_array, len(removes), ctypes.sizeof(RawInputDevice))
            user32.DestroyWindow(hwnd)


class KeyPulseHook:
    """Minimal opt-in Windows WH_KEYBOARD_LL hook emitting parameterless pulses on physical key-downs.

    Privacy invariant: never reads vkCode, scanCode, or characters; inspects only message type and
    LLKHF_INJECTED flags, then calls `on_pulse()` with zero arguments. Never swallows any key.
    """

    def __init__(self, on_pulse: Callable[[], None]) -> None:
        if sys.platform != "win32":
            raise OSError("key pulse capture needs Windows")
        self._on_pulse = on_pulse
        self._thread: threading.Thread | None = None
        self._thread_id = 0
        self._ready = threading.Event()
        self._error: BaseException | None = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._ready.clear()
        self._error = None
        self._thread = threading.Thread(target=self._run, name="neos75-key-pulse", daemon=True)
        self._thread.start()
        self._ready.wait(5)
        if self._error is not None:
            self._thread = None
            raise self._error

    def stop(self) -> None:
        thread = self._thread
        if thread is None:
            return
        self._thread = None
        if self._thread_id:
            ctypes.WinDLL("user32").PostThreadMessageW(self._thread_id, 0x0012, 0, 0)  # WM_QUIT
        thread.join(2)

    def _run(self) -> None:
        global _ACTIVE_PULSE_HOOKS
        import ctypes.wintypes as w

        lresult = ctypes.c_ssize_t
        hookproc = ctypes.WINFUNCTYPE(lresult, ctypes.c_int, w.WPARAM, w.LPARAM)
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        user32.SetWindowsHookExW.restype = w.HHOOK
        user32.SetWindowsHookExW.argtypes = (ctypes.c_int, hookproc, w.HINSTANCE, w.DWORD)
        user32.CallNextHookEx.restype = lresult
        user32.CallNextHookEx.argtypes = (w.HHOOK, ctypes.c_int, w.WPARAM, w.LPARAM)
        user32.UnhookWindowsHookEx.argtypes = (w.HHOOK,)
        user32.PeekMessageW.argtypes = (ctypes.POINTER(w.MSG), w.HWND, w.UINT, w.UINT, w.UINT)
        user32.GetMessageW.argtypes = (ctypes.POINTER(w.MSG), w.HWND, w.UINT, w.UINT)
        user32.DispatchMessageW.argtypes = (ctypes.POINTER(w.MSG),)
        kernel32.GetModuleHandleW.restype = w.HMODULE
        kernel32.GetModuleHandleW.argtypes = (w.LPCWSTR,)

        hook = None

        @hookproc
        def proc(code: int, wparam: int, lparam: int) -> int:
            if code == 0 and lparam:
                flags = ctypes.c_uint32.from_address(lparam + 8).value
                if should_emit_key_pulse(wparam, flags):
                    try:
                        self._on_pulse()
                    except Exception:  # noqa: BLE001 - never let a callback break the system-wide hook
                        pass
            return user32.CallNextHookEx(hook, code, wparam, lparam)

        registered = False
        msg = w.MSG()
        try:
            self._thread_id = kernel32.GetCurrentThreadId()
            # Ensure the thread's Win32 message queue exists before start() returns so WM_QUIT never races.
            user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
            hinstance = kernel32.GetModuleHandleW(None)
            hook = user32.SetWindowsHookExW(13, proc, hinstance, 0)  # WH_KEYBOARD_LL
            if not hook:
                raise ctypes.WinError(ctypes.get_last_error())
            with _PULSE_LOCK:
                _ACTIVE_PULSE_HOOKS += 1
                registered = True
        except BaseException as exc:  # noqa: BLE001
            self._error = exc
            self._ready.set()
            return

        self._ready.set()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            if registered:
                with _PULSE_LOCK:
                    _ACTIVE_PULSE_HOOKS = max(0, _ACTIVE_PULSE_HOOKS - 1)
            if hook:
                user32.UnhookWindowsHookEx(hook)
