"""Cross-platform widget data: system load, now playing, and playback spectrum.

Each provider samples on its own background thread and keeps the latest values, so the render loop never
waits on a slow source. `snapshot()` returns plain JSON-able dicts.
"""
from __future__ import annotations

import math
import os
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager
from typing import Protocol

from . import _artwork
from .artwork_sources import ArtworkLoader, ArtworkSource
from .netease_artwork import netease_artwork
from .platform_mac import MacAudioCapture, MacMediaSource, MacSystemSensors
from .platform_win import WindowsMediaSource, WindowsSystemSensors
from ._spectrum import SpectrumAnalyzer, WasapiDeviceChanged, WasapiLoopback, unpack_audio_frames


DEFAULT_ARTWORK_SOURCES: tuple[ArtworkSource, ...] = (netease_artwork,)


class SystemSensors(Protocol):
    def read(self) -> dict: ...
    def close(self) -> None: ...


class AudioCapture(Protocol):
    sample_rate: int
    channels: int
    sample_fmt: str
    device_id: str

    def read_packets(self) -> list[tuple[bytes | None, int]]: ...
    def default_device_id(self) -> str | None: ...


class SystemProvider:
    """CPU, memory, system-disk usage, bidirectional network throughput (psutil) and platform GPU/thermal sensors."""

    DISK_EVERY_TICKS = 15
    TRAFFIC_HISTORY = 60

    def __init__(self, interval: float = 1.0, sensors: SystemSensors | None = None,
                 on_traffic: Callable[[dict], None] | None = None) -> None:
        import psutil
        self._psutil = psutil
        self._interval = interval
        self._sensors = sensors or (MacSystemSensors() if sys.platform == "darwin" else WindowsSystemSensors())
        self._on_traffic = on_traffic
        self._data = {"cpu": 0, "mem": 0, "disk": 0, "net": 0.0, "net_up": 0.0, "gpu": None, "temp": None,
                      "gpu_temp_c": None, "soc_temp_c": None, "temp_source": None, "thermal_state": None}
        self._traffic_lock = threading.Lock()
        self._traffic_history: deque[list[float]] = deque(maxlen=self.TRAFFIC_HISTORY)
        self._traffic_last: dict | None = None
        self._last_net = None
        self._last_net_mono: float | None = None
        self._last_net_wall: float | None = None
        try:
            self._disk_root = psutil.disk_partitions()[0].mountpoint
        except Exception:  # noqa: BLE001
            self._disk_root = os.path.abspath(os.sep)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="neos75-system", daemon=True)

    def start(self) -> SystemProvider:
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join()
        self._sensors.close()

    def snapshot(self) -> dict:
        return dict(self._data)

    def traffic_snapshot(self) -> dict | None:
        with self._traffic_lock:
            if self._traffic_last is None:
                return None
            return {**self._traffic_last, "history": [list(row) for row in self._traffic_last["history"]]}

    def _build_traffic(self, down_mb: float, up_mb: float) -> dict:
        history = [list(row) for row in self._traffic_history]
        return {
            "down": round(down_mb, 2),
            "up": round(up_mb, 2),
            "unit": "MB/s",
            "interval_s": self._interval,
            "samples": len(history),
            "peak_down": max((r[0] for r in history), default=0.0),
            "peak_up": max((r[1] for r in history), default=0.0),
            "history": history,
        }

    def _step_network(self, net, now_mono: float, now_wall: float) -> tuple[float, float, dict | None]:  # noqa: ANN001
        """Compute bidirectional MB/s from one `net_io_counters()` sample without negative values or wake spikes."""
        if net is None:
            self._last_net = None
            self._last_net_mono = None
            self._last_net_wall = None
            return 0.0, 0.0, None
        if self._last_net is None or self._last_net_mono is None or self._last_net_wall is None:
            self._last_net = net
            self._last_net_mono = now_mono
            self._last_net_wall = now_wall
            return 0.0, 0.0, None

        dt = now_mono - self._last_net_mono
        wall_dt = now_wall - self._last_net_wall
        if dt < 0.05:
            return float(self._data["net"]), float(self._data["net_up"]), None

        gap_limit = max(self._interval * 5.0, 10.0)
        if dt > gap_limit or abs(wall_dt - dt) > gap_limit:
            # Sleep/resume or long scheduler stall: re-baseline cleanly and discard pre-sleep history.
            self._last_net, self._last_net_mono, self._last_net_wall = net, now_mono, now_wall
            with self._traffic_lock:
                self._traffic_history.clear()
                payload = self._build_traffic(0.0, 0.0)
                self._traffic_last = payload
            return 0.0, 0.0, payload

        d_recv = net.bytes_recv - self._last_net.bytes_recv
        d_sent = net.bytes_sent - self._last_net.bytes_sent
        self._last_net, self._last_net_mono, self._last_net_wall = net, now_mono, now_wall

        if d_recv < 0 and d_sent < 0:
            # Full interface counter reset: re-baseline without emitting a negative rate or spike.
            with self._traffic_lock:
                payload = self._build_traffic(0.0, 0.0)
                self._traffic_last = payload
            return 0.0, 0.0, payload

        down_mb = max(0.0, d_recv / dt / 1e6) if d_recv >= 0 else 0.0
        up_mb = max(0.0, d_sent / dt / 1e6) if d_sent >= 0 else 0.0
        with self._traffic_lock:
            self._traffic_history.append([round(down_mb, 2), round(up_mb, 2)])
            payload = self._build_traffic(down_mb, up_mb)
            self._traffic_last = payload
        return round(down_mb, 1), round(up_mb, 1), payload

    def _read_net_counters(self):  # noqa: ANN202
        try:
            return self._psutil.net_io_counters()
        except Exception:  # noqa: BLE001
            return None

    def _run(self) -> None:
        ps = self._psutil
        ps.cpu_percent(None)
        self._step_network(self._read_net_counters(), time.monotonic(), time.time())
        try:
            disk = round(ps.disk_usage(self._disk_root).percent)
        except OSError:
            disk = 0
        self._data["disk"] = disk
        self._data.update(self._sensors.read())
        tick = 1
        while not self._stop.wait(self._interval):
            down, up, traffic = self._step_network(self._read_net_counters(), time.monotonic(), time.time())
            if tick % self.DISK_EVERY_TICKS == 0:
                try:
                    disk = round(ps.disk_usage(self._disk_root).percent)
                except OSError:
                    pass
            data = {"cpu": round(ps.cpu_percent(None)), "mem": round(ps.virtual_memory().percent),
                    "disk": disk, "net": down, "net_up": up}
            if tick % 2 == 0:
                data.update(self._sensors.read())
            tick += 1
            self._data.update(data)
            if traffic is not None and self._on_traffic is not None:
                self._on_traffic(traffic)


class MediaClock:
    """One source's last sample and its monotonic playback position, shared by all platforms."""
    EMPTY = {"title": "", "artist": "", "album": "", "playing": False, "pos": 0.0, "dur": 0.0,
             "app": "", "has_media": False, "artwork": "", "artwork_id": "", "artwork_color": ""}

    def __init__(self, now=time.monotonic, ttl=None, *, covers: ArtworkLoader | None = None,
                 artwork_grace_s: float = 0.0):
        self._covers = covers
        self._artwork_grace_s = max(0.0, float(artwork_grace_s))
        self._original: _artwork.NormalizedArtwork | None = None
        self._now = now
        self._ttl = ttl
        self._lock = threading.Lock()
        self._data = {}
        self._at = 0.0
        self._rate = 1.0
        # Brief transition hold: when a player publishes new track metadata before its cover art
        # (common in macOS Apple Music and streaming SMTC/MediaRemote), hold the previous track
        # briefly so pages never flash the coverless fallback vinyl before the real artwork arrives.
        self._pending: dict | None = None
        self._pending_at = 0.0
        self._pending_rate = 1.0
        self._pending_deadline = 0.0
        self._pending_held_art: _artwork.NormalizedArtwork | None = None

    def _clear_pending(self) -> None:
        self._pending = None
        self._pending_at = 0.0
        self._pending_rate = 1.0
        self._pending_deadline = 0.0
        self._pending_held_art = None

    def _promote_pending(self) -> None:
        assert self._pending is not None
        self._data = self._pending
        self._at = self._pending_at
        self._rate = self._pending_rate
        self._original = None
        self._clear_pending()

    def _snapshot(self, now):
        if self._pending is not None:
            resolved = self._covers.best(None) if self._covers else None
            if resolved is not None or now >= self._pending_deadline:
                self._promote_pending()
        if not self._data or (self._ttl is not None and now - self._at >= self._ttl):
            self._data = {}
            self._original = None
            self._rate = 1.0
            self._clear_pending()
            return self.EMPTY.copy()
        row = self._data.copy()
        if self._pending is not None:
            art = self._pending_held_art or self._original
        else:
            art = self._covers.best(self._original) if self._covers else self._original
        row.update(artwork=art.data_url if art else "", artwork_id=art.artwork_id if art else "",
                   artwork_color=art.color if art else "")
        if row["playing"]:
            row["pos"] += max(0.0, now - self._at) * self._rate
        if row["dur"]:
            row["pos"] = min(row["pos"], row["dur"])
        return row

    def snapshot(self):
        with self._lock:
            return self._snapshot(self._now())

    def _resolve_artwork(self, row: dict, same: bool) -> _artwork.NormalizedArtwork | None:
        # Native sources omit unchanged images. Never use an enhanced cover as the next
        # lookup's reference, even when it has replaced the system thumbnail on screen.
        previous = self._original if same else None
        if "artwork_bytes" in row:
            raw = row["artwork_bytes"]
            if isinstance(raw, (bytes, bytearray)):
                return (_artwork.normalize_artwork_bytes(bytes(raw)) or previous) if raw else None
        elif "artwork_b64" in row:
            encoded = row["artwork_b64"]
            if isinstance(encoded, str):
                if not encoded:
                    return None
                return _artwork.normalize_artwork_b64(encoded, helper_jpeg=True) or previous
        elif "artwork" in row:
            art = row["artwork"]
            if isinstance(art, _artwork.NormalizedArtwork):
                return art
            if isinstance(art, str):
                return (_artwork.normalize_artwork_b64(art) or previous) if art.strip() else None
        elif row.get("artwork_id") == "":
            return None
        return previous

    def update(self, row):
        with self._lock:
            if row is None:
                self._original = None
                self._clear_pending()
                if self._covers:
                    self._covers.select(None, None)
                self._data = {}
                self._rate = 1.0
                return
            now = self._now()
            if self._pending is not None and now >= self._pending_deadline:
                self._promote_pending()
            held_art = (
                self._pending_held_art
                if self._pending is not None
                else (self._covers.best(self._original) if self._covers else self._original)
            )
            previous = self._snapshot(now)
            data = {k: row.get(k, "") for k in ("title", "artist", "album", "app", "source")}
            same_active = bool(self._data) and all(
                data[k] == self._data.get(k) for k in ("app", "source", "title", "artist", "album")
            )
            same_pending = self._pending is not None and all(
                data[k] == self._pending.get(k) for k in ("app", "source", "title", "artist", "album")
            )
            dur = row.get("dur", 0) or 0.0
            pos = row.get("pos")
            if pos is None:
                if same_pending and self._pending is not None:
                    base_pos = self._pending["pos"] + (
                        max(0.0, now - self._pending_at) * self._pending_rate if self._pending["playing"] else 0.0
                    )
                    resolved_pos = base_pos
                elif same_active:
                    resolved_pos = previous["pos"]
                else:
                    resolved_pos = 0.0
            else:
                resolved_pos = max(0.0, float(pos))
            if dur:
                resolved_pos = min(resolved_pos, dur)
            raw_rate = row.get("rate")
            rate = (float(raw_rate)
                    if type(raw_rate) in (int, float) and 0 < raw_rate <= 16 and math.isfinite(raw_rate)
                    else 1.0)
            data.update(has_media=True, playing=bool(row.get("playing", False)), dur=dur, pos=resolved_pos)
            art = self._resolve_artwork(row, same_active)
            if self._covers:
                self._covers.select(row, art)
            resolved_art = self._covers.best(art) if self._covers else art
            if (self._artwork_grace_s > 0.0 and resolved_art is None
                    and not same_active and bool(self._data) and held_art is not None):
                if same_pending:
                    deadline = self._pending_deadline
                elif self._pending is not None:
                    deadline = min(self._pending_deadline + 0.5, now + self._artwork_grace_s)
                else:
                    deadline = now + self._artwork_grace_s
                self._pending = data
                self._pending_at = now
                self._pending_rate = rate
                self._pending_deadline = deadline
                self._pending_held_art = held_art
                return
            self._clear_pending()
            self._original = art
            self._data, self._at, self._rate = data, now, rate


class ExternalMedia(MediaClock):
    def __init__(self, now=time.monotonic):
        super().__init__(now, ttl=15)

    def push(self, row):
        if not isinstance(row, dict):
            raise ValueError("曲目信息必须是 JSON 对象")
        for key in ("title", "artist", "album", "app", "source"):
            if key in row and not isinstance(row[key], str):
                raise ValueError(f"{key} 必须是字符串")
        if not row.get("title") and not row.get("artist"):
            raise ValueError("缺少 title 或 artist")
        if "playing" in row and not isinstance(row["playing"], bool):
            raise ValueError("playing 必须是布尔值")
        for key in ("pos", "dur"):
            if key in row and (type(row[key]) not in (int, float) or not 0 <= row[key] < math.inf):
                raise ValueError(f"{key} 必须是非负有限秒数")
        if "rate" in row and (type(row["rate"]) not in (int, float) or not (0 < row["rate"] <= 16)
                              or not math.isfinite(row["rate"])):
            raise ValueError("rate 必须是 (0, 16] 内的有限倍速")
        normalized = {"source": "external", **row}
        # These wire fields are reserved for the native helper and SMTC. External
        # artwork must always pass the public data URI validator and JPEG encoder.
        normalized.pop("artwork_b64", None)
        normalized.pop("artwork_bytes", None)
        if "artwork" in row:
            art = _artwork.normalize_external_artwork(row["artwork"])
            normalized["artwork"] = art if art is not None else ""
        self.update(normalized)


class MediaProvider:
    # Unified grace period for late-arriving cover art after a track switch (Apple Music, MediaRemote, SMTC).
    ARTWORK_GRACE_S = 1.5

    def __init__(self, interval=1.0, *, external=None, now=time.monotonic,
                 artwork_sources: Iterable[ArtworkSource] = DEFAULT_ARTWORK_SOURCES,
                 artwork_grace_s: float = ARTWORK_GRACE_S):
        self.external = external if external is not None else ExternalMedia(now)
        self._covers = ArtworkLoader(artwork_sources)
        self._native = MediaClock(now, covers=self._covers, artwork_grace_s=artwork_grace_s)
        self._state = "idle"
        self._interval = interval
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="neos75-media", daemon=True)

    def start(self):
        if sys.platform in ("win32", "darwin"):
            self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        self._covers.stop()
        if self._thread.is_alive():
            self._thread.join(timeout=3)

    def snapshot(self):
        row = self.external.snapshot()
        return row if row["has_media"] else self._native.snapshot()

    @property
    def status(self):
        row = self.external.snapshot()
        if row["has_media"]:
            return {"state": "ok", "native_state": self._state, "source": row.get("source"), "app": row.get("app")}
        native = self._native.snapshot()
        return {"state": self._state, "native_state": self._state,
                "source": native.get("source"), "app": native.get("app")}

    def _publish(self, row, state):
        self._native.update(row)
        self._state = state

    def _run(self):
        source = MacMediaSource() if sys.platform == "darwin" else WindowsMediaSource()
        while not self._stop.is_set():
            try:
                source.run(self._stop, self._interval, self._publish)
            except (FileNotFoundError, ImportError):
                self._publish(None, "unavailable")
            except Exception:
                self._publish(None, "device_error")
            self._stop.wait(2)


class AudioLevelProvider:
    """Real output level of the default playback device (Windows peak meter, per channel): `lvl_l`, `lvl_r`
    0..1. Sampled every 30 ms; a snapshot gives the highest peak since the previous snapshot, falling back
    smoothly (0.25 s time constant) like a peak meter (no fake animation: silence reads 0). Missing pycaw/COM: always 0.
    The widget runner no longer uses it (it polls a COM interface through comtypes every 30 ms; the service
    once died of an access violation in _ctypes): SpectrumProvider gives the same `lvl_l`/`lvl_r`."""

    SAMPLE_S = 0.03
    FALL_S = 0.25        # the shown level falls with this time constant (peak meter ballistics)

    def __init__(self) -> None:
        self._peak = [0.0, 0.0]
        self._shown = [0.0, 0.0]
        self._at = time.monotonic()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="neos75-audio", daemon=True)

    def start(self) -> AudioLevelProvider:
        if sys.platform == "win32":
            self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()

    def snapshot(self) -> dict:
        with self._lock:
            peak, self._peak = self._peak, [0.0, 0.0]
        now = time.monotonic()
        fall = math.exp(-(now - self._at) / self.FALL_S)
        self._at = now
        self._shown = [max(p, s * fall) for p, s in zip(peak, self._shown)]
        return {"lvl_l": round(self._shown[0], 3), "lvl_r": round(self._shown[1], 3)}

    def _meter(self):  # noqa: ANN202
        from ctypes import HRESULT, POINTER, c_float, c_uint
        from comtypes import CLSCTX_ALL, COMMETHOD, GUID, IUnknown, cast
        from pycaw.pycaw import AudioUtilities

        class IAudioMeterInformation(IUnknown):  # pycaw declares only GetPeakValue
            _iid_ = GUID("{C02216F6-8C67-4B5B-9D00-D008E73E0064}")
            _methods_ = (COMMETHOD([], HRESULT, "GetPeakValue", (["out"], POINTER(c_float), "peak")),
                         COMMETHOD([], HRESULT, "GetMeteringChannelCount", (["out"], POINTER(c_uint), "count")),
                         COMMETHOD([], HRESULT, "GetChannelsPeakValues", (["in"], c_uint, "count"),
                                   (["in"], POINTER(c_float), "peaks")))

        device = AudioUtilities.GetDeviceEnumerator().GetDefaultAudioEndpoint(0, 1)  # render, multimedia
        meter = cast(device.Activate(IAudioMeterInformation._iid_, CLSCTX_ALL, None), POINTER(IAudioMeterInformation))
        return meter, c_float

    def _run(self) -> None:
        try:
            import comtypes
            comtypes.CoInitialize()
            meter, c_float = self._meter()
            count = meter.GetMeteringChannelCount()
        except Exception:  # noqa: BLE001 - no audio device or no pycaw: levels stay 0
            return
        values = (c_float * max(1, count))()
        reopen = 0.0
        while not self._stop.wait(self.SAMPLE_S):
            try:
                meter.GetChannelsPeakValues(count, values)
            except Exception:  # noqa: BLE001 - default device changed: reopen once a second
                if time.monotonic() - reopen > 1.0:
                    reopen = time.monotonic()
                    try:
                        meter, c_float = self._meter()
                        count = meter.GetMeteringChannelCount()
                        values = (c_float * max(1, count))()
                    except Exception:  # noqa: BLE001
                        pass
                continue
            left, right = values[0], values[1] if count > 1 else values[0]
            with self._lock:
                self._peak = [max(self._peak[0], left), max(self._peak[1], right)]


class SpectrumProvider:
    """Real spectrum of the default playback device using the platform capture adapter,
    Hann window, 2048-point pure-Python radix-4 real FFT, `BANDS` log-spaced bands from 60 Hz to 16 kHz in
    dBFS, mapped from `FLOOR_DB`..`TOP_DB` to 0..1 (`spec`). Bars rise at once and fall with a 0.2 s time
    constant, like a hi-fi analyser. From the same capture, the output peak per channel `lvl_l`, `lvl_r`
    (0..1, falling with a 0.25 s time constant like a peak meter). Nothing is stored; silence (or no audio
    device) reads zeros."""

    BANDS = 24
    RATE = 48000
    SIZE = 2048
    POLL_S = 0.02
    FLOOR_DB, TOP_DB = -78.0, -18.0
    FALL_S = 0.2
    LVL_FALL_S = 0.25
    DEVICE_CHECK_S = 2.0
    RETRY_S = 2.0

    def __init__(self, capture_factory: Callable[[], AbstractContextManager[AudioCapture]] | None = None) -> None:
        self._capture_factory = capture_factory or (MacAudioCapture if sys.platform == "darwin" else WasapiLoopback)
        self._enabled = capture_factory is not None or sys.platform in ("darwin", "win32")
        self._backend = "core_audio_tap" if sys.platform == "darwin" else "wasapi"
        self._state, self._error = "idle", None
        self._signal_at = float("-inf")
        self._bands = [0.0] * self.BANDS
        self._shown = [0.0] * self.BANDS
        self._peak = [0.0, 0.0]
        self._lvl = [0.0, 0.0]
        self._at = time.monotonic()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="neos75-spectrum", daemon=True)

    def start(self) -> SpectrumProvider:
        if self._enabled:
            self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join()

    @property
    def status(self):
        return {"backend": self._backend, "state": self._state, "error": self._error,
                "signal_active": self._state == "running" and time.monotonic() - self._signal_at < 0.3}

    def snapshot(self) -> dict:
        with self._lock:
            bands, self._bands = self._bands, [0.0] * self.BANDS
            peak, self._peak = self._peak, [0.0, 0.0]
        now = time.monotonic()
        fall = math.exp(-(now - self._at) / self.FALL_S)
        lvl_fall = math.exp(-(now - self._at) / self.LVL_FALL_S)
        self._at = now
        self._shown = [max(b, s * fall) for b, s in zip(bands, self._shown)]
        self._lvl = [max(p, s * lvl_fall) for p, s in zip(peak, self._lvl)]
        return {"spec": [round(v, 3) for v in self._shown],
                "lvl_l": round(self._lvl[0], 3), "lvl_r": round(self._lvl[1], 3)}

    def _run(self) -> None:
        while not self._stop.is_set():
            switched = False
            try:
                self._state = "starting"
                with self._capture_factory() as cap:
                    analyzer = None
                    last_format = None
                    last_dev_check = time.monotonic()
                    last_packet = last_dev_check
                    while not self._stop.wait(self.POLL_S):
                        packets = cap.read_packets()
                        now = time.monotonic()
                        fmt = (cap.sample_rate, cap.channels, cap.device_id, getattr(cap, "generation", 0))
                        if cap.sample_rate and fmt != last_format:
                            last_format = fmt
                            analyzer = SpectrumAnalyzer(rate=cap.sample_rate, size=self.SIZE, bands=self.BANDS,
                                                        floor_db=self.FLOOR_DB, top_db=self.TOP_DB)
                            self._state, self._error = "running", None
                        if analyzer is None:
                            continue
                        if packets:
                            last_packet = now
                            peak_l = 0.0
                            peak_r = 0.0
                            merged: list[float] | None = None
                            for raw, n_frames in packets:
                                if raw is None:
                                    analyzer.push_silence(n_frames)
                                    continue
                                mono, pl, pr = unpack_audio_frames(raw, cap.channels, cap.sample_fmt)
                                if pl > peak_l:
                                    peak_l = pl
                                if pr > peak_r:
                                    peak_r = pr
                                level = analyzer.push_mono(mono)
                                if level is not None:
                                    if merged is None:
                                        merged = level
                                    else:
                                        merged = [a if a >= b else b for a, b in zip(merged, level)]
                            if max(peak_l, peak_r) > 0.01:
                                self._signal_at = now
                            if merged is not None or peak_l > 0.0 or peak_r > 0.0:
                                with self._lock:
                                    if merged is not None:
                                        self._bands = [a if a >= b else b for a, b in zip(self._bands, merged)]
                                    if peak_l > self._peak[0]:
                                        self._peak[0] = peak_l
                                    if peak_r > self._peak[1]:
                                        self._peak[1] = peak_r
                        elif now - last_packet > 0.3:
                            analyzer.reset()

                        if now - last_dev_check >= self.DEVICE_CHECK_S:
                            last_dev_check = now
                            cur_id = cap.default_device_id()
                            if cur_id and cap.device_id and cur_id != cap.device_id:
                                switched = True
                                break
            except WasapiDeviceChanged as exc:
                self._state, self._error = "switching", str(exc)
                switched = True
            except Exception as exc:
                self._state = getattr(exc, "code", "unavailable" if isinstance(exc, FileNotFoundError) else "device_error")
                self._error = str(exc)
                if self._state in ("unsupported", "permission_denied"):
                    return
            if not switched and self._stop.wait(self.RETRY_S):
                break
        self._state = "stopped"
