"""Video Picture-in-Picture / window capture provider (`pip`).

Receives 480x360 JPEG frames pushed by the desktop app's cross-platform
`desktopCapturer` bridge (auto-detecting browser Picture-in-Picture windows or
any user-selected window/screen) and delivers them both to the `pip` live feed
and directly to `WidgetRunner`'s RAM fast-path for high-FPS V6 streaming.

Capture is strictly demand-driven: `want_capture` is True only while a page
subscribing to `pip` is active on the keyboard screen, keeping idle CPU at 0%.
"""
from __future__ import annotations

import copy
import io
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

from .. import constants as c
from ._provider_util import (
    clamp_int as _clamp_int,
    parse_bool,
    read_json_file,
    write_json_atomic,
)
from .capabilities import FeedProvider
from .feeds import FeedHub

STORAGE_VERSION = 1
STORAGE_FILENAME = "pip_state.json"
MAX_FRAME_BYTES = 512 * 1024
FRAME_STALE_S = 2.5
VALID_MODES = frozenset({"auto_pip", "window", "screen"})
VALID_FITS = frozenset({"cover", "contain"})


def _fit_image(img: Image.Image, fit: str) -> Image.Image:
    """Ensure incoming frame is 480x360 RGB matching the selected fit mode."""
    rgb = img.convert("RGB") if img.mode != "RGB" else img
    w, h = c.PANEL_SIZE
    if rgb.size == (w, h):
        return rgb
    if fit == "contain":
        contained = ImageOps.contain(rgb, (w, h), method=Image.Resampling.BILINEAR)
        canvas = Image.new("RGB", (w, h), (0, 0, 0))
        x = (w - contained.width) // 2
        y = (h - contained.height) // 2
        canvas.paste(contained, (x, y))
        return canvas
    return ImageOps.fit(rgb, (w, h), method=Image.Resampling.BILINEAR)


class PipProvider(FeedProvider):
    """Demand-driven window / browser Picture-in-Picture frame provider (`pip`)."""

    name = "pip"
    title = "画中画投屏"
    description = "自动捕捉浏览器画中画小窗或指定桌面窗口，直推键盘副屏播放。"
    topic_prefix = "pip"
    exact_topic = True
    opt_in = False
    privacy_sensitive = True

    def __init__(
        self,
        hub: FeedHub,
        *,
        cache_root: Path | None = None,
        log: Callable[[str], None] | None = None,
        on_change: Callable[[dict[str, Any]], None] | None = None,
        now: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(hub, cache_root=cache_root, log=log, cycle_scoped=False)
        self._io_lock = threading.Lock()
        self._on_change = on_change
        self._now = now

        self._mode: str = "auto_pip"
        self._source_id: str = ""
        self._source_name: str = ""
        self._fit: str = "cover"
        self._fps: int = 20
        self._quality: int = 74
        self._show_hud: bool = True

        self._want_capture: bool = False
        self._active_source_id: str = ""
        self._active_source_name: str = ""
        self._capture_error: str | None = None
        self._available_sources: list[dict[str, Any]] = []

        self._frame_seq: int = 0
        self._latest_jpeg: bytes | None = None
        self._latest_image: Image.Image | None = None
        self._latest_image_seq: int = 0
        self._last_frame_at: float = 0.0
        self._frame_times: deque[float] = deque(maxlen=24)

        loaded = self._load_from_disk()
        with self._lock:
            if loaded is not None:
                self._apply_loaded_locked(loaded)
            self._state = "ready" if self._is_enabled_locked() else "disabled"
            payload = self._payload_locked()
        self._publish(payload, notify_bus=False)

    def default_config(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "mode": "auto_pip",
            "fit": "cover",
            "fps": 20,
            "quality": 74,
            "show_hud": True,
        }

    def validate_config(self, raw: Mapping[str, Any]) -> dict[str, Any]:
        cfg = super().validate_config(raw)
        mode = str(raw.get("mode") or cfg["mode"]).strip().lower()
        cfg["mode"] = mode if mode in VALID_MODES else "auto_pip"
        fit = str(raw.get("fit") or cfg["fit"]).strip().lower()
        cfg["fit"] = fit if fit in VALID_FITS else "cover"
        cfg["fps"] = _clamp_int(raw.get("fps"), cfg["fps"], 8, 30)
        cfg["quality"] = _clamp_int(raw.get("quality"), cfg["quality"], 48, 92)
        cfg["show_hud"] = parse_bool(raw, "show_hud", cfg["show_hud"])
        return cfg

    def _store_path(self) -> Path | None:
        return (self.cache_root / STORAGE_FILENAME) if self.cache_root is not None else None

    def _load_from_disk(self) -> dict[str, Any] | None:
        doc = read_json_file(self._store_path(), log=self.log, label="pip")
        return dict(doc) if isinstance(doc, Mapping) else None

    def _apply_loaded_locked(self, doc: Mapping[str, Any]) -> None:
        mode = str(doc.get("mode") or "auto_pip").strip().lower()
        if mode in VALID_MODES:
            self._mode = mode
        fit = str(doc.get("fit") or "cover").strip().lower()
        if fit in VALID_FITS:
            self._fit = fit
        self._fps = _clamp_int(doc.get("fps"), 20, 8, 30)
        self._quality = _clamp_int(doc.get("quality"), 74, 48, 92)
        if isinstance(doc.get("show_hud"), bool):
            self._show_hud = doc["show_hud"]
        if isinstance(doc.get("source_id"), str):
            self._source_id = doc["source_id"].strip()[:120]
        if isinstance(doc.get("source_name"), str):
            self._source_name = doc["source_name"].strip()[:120]
        self._config.update({
            "mode": self._mode,
            "fit": self._fit,
            "fps": self._fps,
            "quality": self._quality,
            "show_hud": self._show_hud,
        })

    def _persist(self) -> None:
        path = self._store_path()
        if path is None:
            return
        with self._io_lock:
            with self._lock:
                doc = {
                    "v": STORAGE_VERSION,
                    "mode": self._mode,
                    "source_id": self._source_id,
                    "source_name": self._source_name,
                    "fit": self._fit,
                    "fps": self._fps,
                    "quality": self._quality,
                    "show_hud": self._show_hud,
                }
            write_json_atomic(path, doc, prefix=".pip_state.", log=self.log, label="pip")

    def _actual_fps_locked(self, now: float) -> float:
        if len(self._frame_times) < 2 or (now - self._last_frame_at) > FRAME_STALE_S:
            return 0.0
        span = self._frame_times[-1] - self._frame_times[0]
        if span <= 0.05:
            return 0.0
        return round((len(self._frame_times) - 1) / span, 1)

    def _is_streaming_locked(self, now: float) -> bool:
        return (
            self._latest_jpeg is not None
            and self._last_frame_at > 0.0
            and (now - self._last_frame_at) <= FRAME_STALE_S
        )

    def _payload_locked(self) -> dict[str, Any]:
        now = self._now()
        streaming = self._is_streaming_locked(now)
        return {
            "enabled": self._is_enabled_locked(),
            "want_capture": self._want_capture and self._is_enabled_locked(),
            "streaming": streaming,
            "mode": self._mode,
            "source_id": self._source_id,
            "source_name": self._source_name,
            "active_source_id": self._active_source_id if streaming else "",
            "active_source_name": self._active_source_name if streaming else "",
            "fit": self._fit,
            "fps": self._fps,
            "quality": self._quality,
            "show_hud": self._show_hud,
            "actual_fps": self._actual_fps_locked(now),
            "frame_seq": self._frame_seq,
            "error": self._capture_error,
            "sources": copy.deepcopy(self._available_sources),
        }

    def _publish(self, payload: dict[str, Any], *, notify_bus: bool = True) -> None:
        if payload.get("enabled", True):
            self.hub.publish_provider(self.topic_prefix, payload, state="ready")
        else:
            self.hub.clear_provider(self.topic_prefix, state="disabled")
        if notify_bus and self._on_change is not None:
            try:
                self._on_change(payload)
            except Exception as exc:  # noqa: BLE001
                self.log(f"pip change hook: {exc}")

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return self._payload_locked()

    def update_settings(self, raw: Mapping[str, Any]) -> dict[str, Any]:
        with self._lock:
            if "mode" in raw:
                mode = str(raw["mode"]).strip().lower()
                if mode not in VALID_MODES:
                    raise ValueError(f"无效的采集模式：{mode}")
                self._mode = mode
            if "fit" in raw:
                fit = str(raw["fit"]).strip().lower()
                if fit not in VALID_FITS:
                    raise ValueError(f"无效的缩放模式：{fit}")
                self._fit = fit
            if "fps" in raw:
                self._fps = _clamp_int(raw["fps"], self._fps, 8, 30)
            if "quality" in raw:
                self._quality = _clamp_int(raw["quality"], self._quality, 48, 92)
            if "show_hud" in raw:
                self._show_hud = bool(raw["show_hud"])
            if "source_id" in raw:
                self._source_id = str(raw["source_id"] or "").strip()[:120]
            if "source_name" in raw:
                self._source_name = str(raw["source_name"] or "").strip()[:120]
            self._config.update({
                "mode": self._mode,
                "fit": self._fit,
                "fps": self._fps,
                "quality": self._quality,
                "show_hud": self._show_hud,
            })
            self._capture_error = None
            payload = self._payload_locked()
        self._persist()
        self._publish(payload, notify_bus=True)
        return payload

    def apply_page_options(self, options: Mapping[str, str]) -> None:
        if not self.enabled or not options:
            return
        patch: dict[str, Any] = {}
        if options.get("fit") in VALID_FITS:
            patch["fit"] = options["fit"]
        if options.get("fps"):
            patch["fps"] = _clamp_int(options["fps"], self._fps, 8, 30)
        if options.get("hud") in ("0", "1"):
            patch["show_hud"] = options["hud"] == "1"
        if patch:
            self.update_settings(patch)

    def set_available_sources(self, sources: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        cleaned: list[dict[str, Any]] = []
        for item in sources[:80]:
            if not isinstance(item, Mapping):
                continue
            sid = str(item.get("id") or "").strip()[:120]
            name = str(item.get("name") or "").strip()[:120]
            if not sid or not name:
                continue
            kind = "screen" if str(item.get("kind") or "").lower() == "screen" else "window"
            cleaned.append({
                "id": sid,
                "name": name,
                "kind": kind,
                "is_pip": bool(item.get("is_pip", False)),
            })
        with self._lock:
            self._available_sources = cleaned
            payload = self._payload_locked()
        self._publish(payload, notify_bus=False)
        return payload

    def report_status(self, info: Mapping[str, Any]) -> dict[str, Any]:
        with self._lock:
            if "error" in info:
                err = info["error"]
                self._capture_error = str(err)[:160] if err else None
            if info.get("stopped") is True:
                self._active_source_id = ""
                self._active_source_name = ""
                self._last_frame_at = 0.0
                self._frame_times.clear()
            payload = self._payload_locked()
        self._publish(payload, notify_bus=False)
        return payload

    def ingest_frame(
        self,
        raw_jpeg: bytes,
        *,
        source_id: str | None = None,
        source_name: str | None = None,
    ) -> dict[str, Any]:
        """Store a fresh JPEG frame from the desktop capture bridge."""
        if not raw_jpeg or len(raw_jpeg) > MAX_FRAME_BYTES:
            raise ValueError(f"画中画帧大小无效（上限 {MAX_FRAME_BYTES} 字节）")
        if not raw_jpeg.startswith(b"\xff\xd8"):
            raise ValueError("画中画帧必须是 JPEG 格式")
        now = self._now()
        publish_meta = False
        with self._lock:
            was_streaming = self._is_streaming_locked(now)
            prev_name = self._active_source_name
            self._latest_jpeg = raw_jpeg
            self._latest_image = None  # decode lazily on runner read
            self._frame_seq += 1
            self._last_frame_at = now
            self._frame_times.append(now)
            self._capture_error = None
            if source_id is not None:
                self._active_source_id = source_id[:120]
            if source_name is not None:
                self._active_source_name = source_name[:120]
            if (not was_streaming) or (self._active_source_name != prev_name) or (self._frame_seq % 20 == 0):
                publish_meta = True
                payload = self._payload_locked()
            seq = self._frame_seq
        if publish_meta:
            self._publish(payload, notify_bus=False)
        return {"ok": True, "frame_seq": seq}

    def latest_jpeg(self) -> tuple[int, bytes | None]:
        with self._lock:
            if not self._is_streaming_locked(self._now()):
                return 0, None
            return self._frame_seq, self._latest_jpeg

    def latest_image(self) -> tuple[int, Image.Image | None, int]:
        """Return `(frame_seq, RGB 480x360 PIL.Image | None, target_fps)` for runner fast-path."""
        with self._lock:
            now = self._now()
            if not self._is_streaming_locked(now) or self._latest_jpeg is None:
                return 0, None, self._fps
            if self._latest_image is not None and self._latest_image_seq == self._frame_seq:
                return self._frame_seq, self._latest_image, self._fps
            raw = self._latest_jpeg
            seq = self._frame_seq
            fit = self._fit
            fps = self._fps
        try:
            with Image.open(io.BytesIO(raw)) as decoded:
                img = _fit_image(decoded, fit)
        except OSError:
            return 0, None, fps
        with self._lock:
            if self._frame_seq == seq:
                self._latest_image = img
                self._latest_image_seq = seq
        return seq, img, fps

    def sync_subscriptions(self, active_keys: set[str]) -> None:
        super().sync_subscriptions(active_keys)
        changed = False
        with self._lock:
            want = bool(active_keys) and self._is_enabled_locked()
            if want != self._want_capture:
                self._want_capture = want
                changed = True
                if not want:
                    self._last_frame_at = 0.0
                    self._frame_times.clear()
            payload = self._payload_locked()
        if changed:
            self._publish(payload, notify_bus=True)

    def invoke(self, action: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        p = dict(params or {})
        if action == "toggle_fit":
            nxt = "contain" if self._fit == "cover" else "cover"
            return self.update_settings({"fit": nxt})
        if action == "cycle_mode":
            order = ("auto_pip", "window", "screen")
            idx = order.index(self._mode) if self._mode in order else 0
            return self.update_settings({"mode": order[(idx + 1) % len(order)]})
        if action == "next_window":
            with self._lock:
                wins = [s for s in self._available_sources if s.get("kind") == "window"]
                if not wins:
                    return self._payload_locked()
                cur = next((i for i, s in enumerate(wins) if s["id"] == self._source_id), -1)
                nxt_win = wins[(cur + 1) % len(wins)]
            return self.update_settings({"mode": "window", "source_id": nxt_win["id"], "source_name": nxt_win["name"]})
        if action == "configure":
            return self.update_settings(p)
        raise ValueError(f"pip 不支持动作 {action!r}")
