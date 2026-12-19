"""Foreground-only capture. Neither window handles nor capture grants survive a restart."""
from __future__ import annotations

import io
import secrets
import time
from collections import deque
from collections.abc import Mapping

from PIL import Image

from .. import constants as c
from ._provider_util import clamp_int
from .capabilities import DesktopProvider

MAX_FRAME_BYTES = 512 * 1024
FRAME_STALE_S = 2.5


class PipProvider(DesktopProvider):
    name = topic_prefix = "pip"
    max_frame_bytes = MAX_FRAME_BYTES
    title = "画中画投屏"
    description = "仅在画中画页面显示时采集所选窗口或屏幕。"
    exact_topic = privacy_sensitive = True

    def __init__(self, hub, *, cache_root=None, log=None, on_change=None, now=time.monotonic):
        super().__init__(hub, cache_root=cache_root, log=log)
        self._now = now
        self._on_change = on_change
        self._visible = False
        self._armed = False
        self._mode = "auto_pip"
        self._source_id = ""
        self._source_name = ""
        self._capture_id = ""
        self._fit = "cover"
        self._fps = 20
        self._seq = 0
        self._revision = 0
        self._times = deque(maxlen=24)
        self._reset()
        self._publish()

    def _reset(self):
        self._jpeg = self._image = None
        self._error = None
        self._times.clear()

    def _renew(self):
        self._reset()
        self._capture_id = secrets.token_hex(16) if self._visible and self._armed and self.enabled else ""
        self._revision += 1
        return self._publish(command=True)

    def _fresh(self):
        return bool(self._times and self._now() - self._times[-1] <= FRAME_STALE_S)

    def snapshot(self):
        with self._lock:
            span = self._times[-1] - self._times[0] if self._fresh() else 0
            return {
                "enabled": self.enabled, "in_cycle": self.in_cycle, "armed": self._armed, "visible": self._visible,
                "capture_id": self._capture_id, "want_capture": bool(self._capture_id),
                "mode": self._mode, "source_id": self._source_id, "source_name": self._source_name,
                "streaming": self._fresh(), "error": self._error, "revision": self._revision,
                "fit": self._fit, "fps": self._fps,
                "actual_fps": round((len(self._times) - 1) / span, 1) if span > .05 else 0,
            }

    def _publish(self, command=False):
        state = self.snapshot()
        if self.enabled and self.in_cycle:
            self.hub.publish_provider("pip", {k: state[k] for k in (
                "armed", "mode", "streaming", "fit", "fps", "actual_fps", "error")})
        else:
            self.hub.clear_provider("pip", state="empty" if self.enabled else "disabled")
        if command and self._on_change:
            self._on_change(state)
        return state

    def configure(self, config):
        with self._lock:
            old = self.enabled
            super().configure(config)
            if old != self.enabled:
                self._armed = False
                self._source_id = self._source_name = ""
                self._renew()

    def _cycle_changed_locked(self, online):
        if not online:
            self._visible = self._armed = False
            self._source_id = self._source_name = ""
        self._renew()

    def set_foreground(self, visible: bool):
        with self._lock:
            visible = visible and self.in_cycle
            if visible != self._visible:
                self._visible = visible
                self._renew()

    def apply_page_options(self, options):
        self.update_settings({k: options[k] for k in ("fps", "fit") if k in options})

    def update_settings(self, raw: Mapping):
        with self._lock:
            self.require_online()
            if set(raw) - {"mode", "source_id", "source_name", "armed", "fit", "fps"}:
                raise ValueError("不支持的投屏设置")
            mode = raw.get("mode", self._mode)
            if mode not in ("window", "screen", "auto_pip"):
                raise ValueError("请选择有效的投屏模式")
            fit = raw.get("fit", self._fit)
            if fit not in ("cover", "contain"):
                raise ValueError("无效的缩放模式")
            fps = clamp_int(raw.get("fps"), self._fps, 8, 24)
            selecting = any(k in raw for k in ("mode", "source_id", "source_name"))
            armed = raw.get("armed", False if selecting else self._armed)
            if not isinstance(armed, bool) or (armed and not self.enabled):
                raise ValueError("投屏未启用")
            sid = str(raw.get("source_id") or "") if selecting else self._source_id
            name = str(raw.get("source_name") or "")[:160] if selecting else self._source_name
            if armed and mode != "auto_pip" and (not sid.startswith(mode + ":") or not name):
                raise ValueError("请先选择投屏来源")
            if mode == "auto_pip" or not armed:
                sid = name = ""
            before = self._mode, self._source_id, self._source_name, self._armed, self._fit, self._fps
            after = mode, sid, name, armed, fit, fps
            if after == before:
                return self.snapshot()
            self._mode, self._source_id, self._source_name, self._armed, self._fit, self._fps = after
            return self._renew()

    def invoke(self, action, params=None):
        with self._lock:
            if action == "toggle_fit":
                return self.update_settings({"fit": "contain" if self._fit == "cover" else "cover"})
            if action == "stop":
                return self.update_settings({"armed": False})
            raise ValueError("不支持的投屏动作")

    def report_status(self, info):
        with self._lock:
            if self._capture_id and self._capture_id == info.get("capture_id"):
                self._reset()
                self._error = str(info.get("error") or "")[:160] or None
                if info.get("lost") and self._mode != "auto_pip":
                    self._armed = False
                    self._source_id = self._source_name = self._capture_id = ""
                    self._revision += 1
                    return self._publish(command=True)
                return self._publish()
            return self.snapshot()

    def ingest_frame(self, raw_jpeg: bytes, *, capture_id: str):
        if not raw_jpeg or len(raw_jpeg) > MAX_FRAME_BYTES or not raw_jpeg.startswith(b"\xff\xd8"):
            raise ValueError("无效的画中画帧")
        with self._lock:
            if not capture_id or capture_id != self._capture_id:
                return {"ok": False}
        try:
            with Image.open(io.BytesIO(raw_jpeg), formats=["JPEG"]) as decoded:
                if decoded.size != c.PANEL_SIZE:
                    raise ValueError("需要 480×360 画面")
                img = decoded.convert("RGB")
        except (OSError, Image.DecompressionBombError) as exc:
            raise ValueError("画中画帧解码失败") from exc
        with self._lock:
            if capture_id != self._capture_id:
                return {"ok": False}
            first = not self._fresh()
            if first:
                self._times.clear()
            self._jpeg, self._image, self._error = raw_jpeg, img, None
            self._seq += 1
            self._times.append(self._now())
            if first or self._seq % self._fps == 0:
                self._publish()
            return {"ok": True, "frame_seq": self._seq}

    def expire(self):
        with self._lock:
            if self._times and not self._fresh():
                self._reset()
                self._publish()

    def latest_jpeg(self):
        with self._lock:
            return (self._seq, self._jpeg) if self._fresh() else (0, None)

    def latest_image(self):
        with self._lock:
            return (self._seq, self._image, self._fps) if self._fresh() else (0, None, self._fps)


def apply(ctx):
    return ctx.create(PipProvider, on_change=ctx.changed)
