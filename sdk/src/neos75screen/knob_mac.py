"""macOS knob input and actions. Only the native helper talks to IOKit and Quartz."""
from __future__ import annotations

import json
import os
import select
import string
import subprocess
import threading

from . import knobpress
from .live.actions import SCREEN_ACTION_IDS, SCREEN_ACTIONS_BY_ID, SCREEN_ACTIONS_BY_SHORT_ID
from .live.platform_mac import helper_path


MEDIA_KEYS = frozenset(("volume_up", "volume_down", "mute", "play_pause", "media_next", "media_prev"))
MAC_SUPPORTED_KEYS = MEDIA_KEYS.union(
    string.ascii_lowercase, string.digits, "-=,./;'[]\\`",
    ("cmd", "ctrl", "alt", "shift", "enter", "tab", "esc", "space", "backspace", "delete", "home", "end",
     "pageup", "pagedown", "left", "up", "right", "down", "capslock", "insert", "help", "numlock"),
    (f"num{n}" for n in range(10)), (f"f{n}" for n in range(1, 25)),
)


def validate_keys(keys):
    for key in keys:
        if key not in MAC_SUPPORTED_KEYS:
            raise ValueError(f"macOS 快捷键不支持 {key}")
        if key in MEDIA_KEYS and len(keys) != 1:
            raise ValueError(f"macOS 媒体键 {key} 只能单独使用")


def mac_knob_capabilities() -> dict:
    """Backend availability, without opening HID or prompting for permissions."""
    ready = helper_path() is not None
    return dict.fromkeys(("helper_ready", "screen_press", "volume_turns", "volume_press",
                          "suppress_media", "post_shortcut"), ready)


class KnobError(OSError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _worker(command, *args):
    path = helper_path()
    if path is None:
        raise FileNotFoundError("找不到 Neos75Helper")
    return subprocess.Popen([path, command, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            text=True, encoding="utf-8", bufsize=1)


def _close(proc):
    try:
        proc.stdin.close()
    except BrokenPipeError:
        pass
    try:
        proc.wait(timeout=1)
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    proc.stdout.close()


class MacInputSender:
    def __init__(self):
        self._lock = threading.Lock()
        self._proc = None

    def _send(self, op, **fields):
        line = json.dumps({"op": op, **fields}) + "\n"
        with self._lock:
            for attempt in range(2):
                if self._proc is None:
                    self._proc = _worker("action-send")
                proc = self._proc
                try:
                    if proc.poll() is not None:
                        raise BrokenPipeError("Neos75Helper 已退出")
                    proc.stdin.write(line)
                    proc.stdin.flush()
                except BrokenPipeError:
                    self._discard()
                    if attempt:
                        raise
                    continue
                # An absent acknowledgement may follow a successful action. Never
                # duplicate a shortcut/open on retry; restart for the next command.
                if not select.select([proc.stdout], [], [], 2)[0]:
                    self._discard()
                    raise KnobError("helper_timeout", "Neos75Helper 响应超时")
                reply = proc.stdout.readline()
                if not reply:
                    self._discard()
                    raise KnobError("helper_exited", "Neos75Helper 未确认动作即退出")
                result = json.loads(reply)
                if not result["ok"]:
                    raise KnobError(result["code"], result["error"])
                return

    def keys(self, vks_or_tokens):
        from .knobmap import token_for_vk
        keys = [token_for_vk(v) if isinstance(v, int) else v for v in vks_or_tokens]
        validate_keys(keys)
        if len(keys) == 1 and keys[0] in MEDIA_KEYS:
            self.media(keys[0])
        else:
            self._send("keys", keys=keys)

    def media(self, name):
        self._send("media", name=name)

    def wheel(self, notches, horizontal=False, ctrl=False):
        self._send("wheel", notches=notches, horizontal=horizontal, zoom=ctrl)

    def run(self, target):
        try:
            self._send("open", target=target)
        except FileNotFoundError:
            # A relative path beginning with '-' is a filename, never an open option.
            target = os.path.expanduser(target)
            subprocess.run(["/usr/bin/open", os.path.abspath(target) if target.startswith("-") else target], check=True)

    def calculator(self):
        try:
            self._send("calculator")
        except FileNotFoundError:
            subprocess.run(["/usr/bin/open", "/System/Applications/Calculator.app"], check=True)

    def _discard(self):
        if self._proc is not None:
            _close(self._proc)
            self._proc = None

    def close(self):
        with self._lock:
            self._discard()


class MacKnobInputHook:
    def __init__(self, on_event, screen_press=True, block_screen_press=True, volume_turns=False,
                 volume_press=False, devices=knobpress.DEFAULT_DEVICES, tap_ms=knobpress.DEFAULT_TAP_MS,
                 releases=False, *, via_keys=None, suppress_media=False, on_error=None,
                 screen_actions=None, on_trigger=None, activity=False, on_activity=None):
        self._event = on_event
        self._error = on_error or (lambda code, message: None)
        self._trigger = on_trigger
        self._activity = on_activity if activity else None
        self._releases = releases
        self._args = ["--devices", ",".join(f"{vid:04x}:{pid:04x}" for vid, pid in devices), "--tap-ms", str(tap_ms)]
        via_keys = via_keys or {}
        consumer_turns = volume_turns and not {"cw", "ccw"}.issubset(via_keys)
        flags = [("--screen-press", screen_press), ("--volume-turns", consumer_turns),
                 ("--volume-press", volume_press and "press" not in via_keys), ("--suppress-media", suppress_media),
                 ("--activity", activity)]
        self._args.extend(flag for flag, enabled in flags if enabled)
        if via_keys:
            self._args.extend(["--via-map", ",".join(f"{k}:{v}" for k, v in via_keys.items())])
        used_via = {str(v).lower() for v in via_keys.values()}
        clean_actions: list[str] = []
        for item in screen_actions or ():
            if not isinstance(item, str):
                continue
            token = item.strip().lower()
            action = SCREEN_ACTIONS_BY_SHORT_ID.get(token) or SCREEN_ACTIONS_BY_ID.get(token)
            if action is None or action.f_key.lower() in used_via or action.short_id in clean_actions:
                continue
            clean_actions.append(action.short_id)
        if clean_actions:
            self._args.extend(["--screen-actions", ",".join(clean_actions)])
        self.ready = None
        self._proc = self._thread = None
        self._stopping = threading.Event()
        self._started = threading.Event()
        self._failure = None

    @property
    def running(self):
        thread = self._thread
        return bool(self.ready and not self._failure and thread is not None and thread.is_alive())

    def start(self):
        if self._proc is not None:
            return
        self._started.clear()
        self._stopping.clear()
        self._failure = self.ready = None
        try:
            self._proc = _worker("knob-listen", *self._args)
        except FileNotFoundError as exc:
            self._error("helper_missing", str(exc))
            raise KnobError("helper_missing", str(exc)) from exc
        self._thread = threading.Thread(target=self._read, name="neos75-mac-knob", daemon=True)
        self._thread.start()
        if not self._started.wait(2):
            self.stop()
            self._error("hid_error", "旋钮监听启动超时")
            raise KnobError("hid_error", "旋钮监听启动超时")
        if self.ready is None and self._failure is not None:
            self.stop()
            raise self._failure

    def _read(self):
        try:
            for line in self._proc.stdout:
                row = json.loads(line)
                if row["type"] == "ready" and row["hid"] is True:
                    self.ready = row
                    self._started.set()
                elif row["type"] == "error":
                    raise KnobError(row["code"], row["message"])
                elif row["type"] == "event" and self.ready:
                    knob, value = row["knob"], row["value"]
                    if knob in ("volume", "screen") and value in (-1, 0, 1, 2) and (self._releases or value != 2):
                        self._event(knob, value)
                elif row["type"] == "activity" and self.ready:
                    # Keyless wired-sleep pulse: the helper sends no usage or value.
                    if self._activity is not None:
                        self._activity()
                elif row["type"] == "trigger" and self.ready:
                    trigger = row.get("trigger")
                    if isinstance(trigger, str) and trigger in SCREEN_ACTION_IDS and self._trigger is not None:
                        self._trigger(trigger)
            raise KnobError("helper_exited", "旋钮监听已退出")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            if not self._stopping.is_set():
                self._failure = KnobError(getattr(exc, "code", "hid_error"), str(exc))
                self._error(self._failure.code, str(exc))
        finally:
            self._started.set()

    def stop(self):
        self._stopping.set()
        if self._proc is not None:
            _close(self._proc)
            if self._thread is not threading.current_thread():
                self._thread.join()
            self._proc = self._thread = None
