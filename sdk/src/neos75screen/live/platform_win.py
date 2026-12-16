"""Native Windows widget sources. WinRT and vendor libraries are opened only on demand."""
from __future__ import annotations

import asyncio
import ctypes
from datetime import datetime, timezone
import math
import shutil
import subprocess
import sys

from .apple_music import is_apple_music, smtc_artist_album


class _NvmlGpu:
    """In-process NVIDIA GPU utilization and temperature via NVML (ctypes or pynvml), avoiding a
    `nvidia-smi` child process (~60 ms) every two seconds."""

    class _Utilization(ctypes.Structure):
        _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]

    def __init__(self) -> None:
        self._lib = None
        self._handle = None
        self._pynvml = None
        if sys.platform == "darwin":
            return
        candidates = (
            ("nvml.dll", r"C:\Windows\System32\nvml.dll", r"C:\Program Files\NVIDIA Corporation\NVSMI\nvml.dll")
            if sys.platform == "win32"
            else ("libnvidia-ml.so.1", "libnvidia-ml.so")
        )
        for name in candidates:
            try:
                lib = ctypes.WinDLL(name) if sys.platform == "win32" else ctypes.CDLL(name)
                lib.nvmlInit_v2.argtypes = []
                lib.nvmlInit_v2.restype = ctypes.c_int
                lib.nvmlShutdown.argtypes = []
                lib.nvmlShutdown.restype = ctypes.c_int
                lib.nvmlDeviceGetHandleByIndex_v2.argtypes = [ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)]
                lib.nvmlDeviceGetHandleByIndex_v2.restype = ctypes.c_int
                lib.nvmlDeviceGetUtilizationRates.argtypes = [ctypes.c_void_p, ctypes.POINTER(self._Utilization)]
                lib.nvmlDeviceGetUtilizationRates.restype = ctypes.c_int
                lib.nvmlDeviceGetTemperature.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_uint)]
                lib.nvmlDeviceGetTemperature.restype = ctypes.c_int
                if lib.nvmlInit_v2() != 0:
                    continue
                handle = ctypes.c_void_p()
                if lib.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(handle)) != 0:
                    lib.nvmlShutdown()
                    continue
                self._lib, self._handle = lib, handle
                return
            except Exception:  # noqa: BLE001
                continue
        try:
            import pynvml
            pynvml.nvmlInit()
            self._handle = pynvml.nvmlDeviceGetHandleByIndex(0)
            self._pynvml = pynvml
        except Exception:  # noqa: BLE001
            self._pynvml = None

    @property
    def available(self) -> bool:
        return self._lib is not None or self._pynvml is not None

    def read(self) -> tuple[int, int | None] | None:
        if self._lib is not None:
            util = self._Utilization()
            temp = ctypes.c_uint()
            if self._lib.nvmlDeviceGetUtilizationRates(self._handle, ctypes.byref(util)) != 0:
                return None
            has_temp = self._lib.nvmlDeviceGetTemperature(self._handle, 0, ctypes.byref(temp)) == 0
            return int(util.gpu), (int(temp.value) if has_temp else None)
        if self._pynvml is not None:
            try:
                u = int(self._pynvml.nvmlDeviceGetUtilizationRates(self._handle).gpu)
                t = int(self._pynvml.nvmlDeviceGetTemperature(self._handle, 0))
                return u, t
            except Exception:  # noqa: BLE001
                return None
        return None

    def close(self) -> None:
        lib, self._lib = self._lib, None
        if lib is not None:
            try:
                lib.nvmlShutdown()
            except Exception:  # noqa: BLE001
                pass


class WindowsSystemSensors:
    def __init__(self):
        self._last = (0, None)
        self._nvml = _NvmlGpu()
        self._nvidia = None if self._nvml.available or sys.platform == "darwin" else shutil.which("nvidia-smi")
        self._smi_failures = 0

    def close(self):
        self._nvml.close()

    def read(self):
        gpu, temp = self._last = self._gpu()
        return {"gpu": gpu, "temp": temp, "gpu_temp_c": temp, "soc_temp_c": None,
                "temp_source": "gpu" if temp is not None else None, "thermal_state": None}

    def _gpu(self) -> tuple[int, int | None]:
        reading = self._nvml.read()
        if reading is not None:
            return reading
        if not self._nvidia or self._smi_failures >= 3:
            return self._last
        try:
            out = subprocess.run([self._nvidia, "--query-gpu=utilization.gpu,temperature.gpu", "--format=csv,noheader,nounits"],
                                 capture_output=True, text=True, timeout=3, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            util, temp = (round(float(x)) for x in out.stdout.strip().splitlines()[0].split(","))
            self._smi_failures = 0
            return util, temp
        except Exception:  # noqa: BLE001 - a missing or busy driver just leaves the last value
            self._smi_failures += 1
            return self._last


_SMTC_OPENED = 1
_SMTC_CHANGING = 2
_SMTC_STOPPED = 3
_SMTC_PLAYING = 4
_SMTC_PAUSED = 5
_SMTC_MAX_OPEN_EXTRAPOLATION_S = 86400.0
_SMTC_PROPS_TIMEOUT_S = 1.0
_SMTC_THUMB_TIMEOUT_S = 1.0
_SMTC_THUMB_MAX_BYTES = 4 * 1024 * 1024
_SMTC_THUMB_MAX_ATTEMPTS = 3


def _td_seconds(value) -> float | None:
    if value is None:
        return None
    try:
        sec = float(value.total_seconds())
    except (AttributeError, TypeError, ValueError):
        return None
    return sec if math.isfinite(sec) else None


def _utc_timestamp(dt: datetime | None) -> float | None:
    if dt is None:
        return None
    try:
        if getattr(dt, "year", 0) < 2000:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        ts = dt.timestamp()
    except (AttributeError, OSError, OverflowError, TypeError, ValueError):
        return None
    return ts if math.isfinite(ts) else None


def _valid_rate(value) -> float:
    if type(value) in (int, float) and 0 < value <= 16 and math.isfinite(value):
        return float(value)
    return 1.0


def _is_netease_app(app_id: str) -> bool:
    name = (app_id or "").strip().lower().replace("/", "\\").rsplit("\\", 1)[-1]
    return name == "cloudmusic.exe" or "netease.cloudmusic" in (app_id or "").lower()


class WindowsMediaSource:
    """Windows GSMTC media source with timeline extrapolation and optional NetEase metadata."""

    def __init__(self, *, utc_now=None, netease_elog=None) -> None:
        self._utc_now = utc_now or (lambda: datetime.now(timezone.utc))
        self._netease_elog = netease_elog
        self._netease_elog_initialized = netease_elog is not None
        self._preferred_app: str = ""
        # (app, track_key, playing, rate, pos_raw, stamp_ts, stale_anchor)
        self._last_anchor: tuple[str, tuple[str, str, str], bool, float, float | None, float | None, bool] | None = None
        # (app, track_key, attempts, resolved)
        self._artwork_state: tuple[str, tuple[str, str, str], int, bool] | None = None

    def _get_netease_elog(self):
        if not self._netease_elog_initialized:
            self._netease_elog_initialized = True
            if sys.platform == "win32":
                from .netease_elog import NetEaseElogReader
                self._netease_elog = NetEaseElogReader()
        return self._netease_elog

    def run(self, stop, interval, publish):
        asyncio.run(self._run(stop, interval, publish))

    async def _run(self, stop, interval, publish):
        from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as Manager
        manager = await Manager.request_async()
        while not stop.is_set():
            try:
                row = await self.sample(manager)
                publish(row, "ok" if row else "not_running")
            except Exception:  # sessions can disappear during an async read
                publish(None, "device_error")
            if stop.wait(interval):
                break

    async def _read_session(self, entry: dict) -> dict | None:
        session = entry["session"]
        try:
            props = await asyncio.wait_for(session.try_get_media_properties_async(), timeout=_SMTC_PROPS_TIMEOUT_S)
            timeline = session.get_timeline_properties()
        except Exception:  # noqa: BLE001 - session disappeared or hung mid-read
            return None
        title = getattr(props, "title", None) or ""
        artist = getattr(props, "artist", None) or ""
        album = getattr(props, "album_title", None) or ""
        if is_apple_music(entry["app"]):
            artist, album = smtc_artist_album(artist, album)
            artist = artist or getattr(props, "album_artist", None) or ""
        if not title and not artist:
            return None
        thumbnail = getattr(props, "thumbnail", None)
        return {**entry, "title": title, "artist": artist, "album": album,
                "timeline": timeline, "thumbnail": thumbnail}

    async def _read_thumbnail(self, thumbnail) -> bytes | None:
        if thumbnail is None:
            return None
        stream = None
        try:
            stream = await asyncio.wait_for(thumbnail.open_read_async(), timeout=_SMTC_THUMB_TIMEOUT_S)
            if stream is None:
                return None
            # Duck-typed shortcut for offline unit tests.
            read_all = getattr(stream, "read_bytes", None)
            if callable(read_all):
                raw = read_all()
                if asyncio.iscoroutine(raw):
                    raw = await asyncio.wait_for(raw, timeout=_SMTC_THUMB_TIMEOUT_S)
                if isinstance(raw, (bytes, bytearray)) and 0 < len(raw) <= _SMTC_THUMB_MAX_BYTES:
                    return bytes(raw)
                return None

            size = int(getattr(stream, "size", 0) or 0)
            if size <= 0 or size > _SMTC_THUMB_MAX_BYTES:
                return None
            from winrt.windows.storage.streams import Buffer, DataReader, InputStreamOptions
            buf = Buffer(size)
            read_result = await asyncio.wait_for(
                stream.read_async(buf, size, InputStreamOptions.READ_AHEAD),
                timeout=_SMTC_THUMB_TIMEOUT_S,
            )
            target = read_result if read_result is not None else buf
            length = int(getattr(target, "length", 0) or 0)
            if length <= 0 or length > _SMTC_THUMB_MAX_BYTES:
                return None
            try:
                return bytes(memoryview(target)[:length])
            except TypeError:
                reader = DataReader.from_buffer(target)
                try:
                    out = bytearray(length)
                    reader.read_bytes(out)
                    return bytes(out)
                finally:
                    reader.close()
        except ImportError:
            raise
        except Exception:  # noqa: BLE001 - thumbnail stream vanished, timed out or invalid
            return None
        finally:
            close = getattr(stream, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:  # noqa: BLE001
                    pass

    async def _pick_session(self, manager) -> dict | None:
        current = None
        try:
            current = manager.get_current_session()
        except Exception:  # noqa: BLE001
            current = None
        sessions = []
        get_sessions = getattr(manager, "get_sessions", None)
        if callable(get_sessions):
            try:
                sessions = list(get_sessions() or ())
            except Exception:  # noqa: BLE001
                sessions = []
        if not sessions:
            if current is None:
                return None
            sessions = [current]

        current_app = (getattr(current, "source_app_user_model_id", None) or "") if current is not None else ""

        def current_match(session, app: str) -> int:
            if current is None:
                return 0
            if session is current:
                return 2
            try:
                if session == current:
                    return 2
            except Exception:  # noqa: BLE001
                pass
            return 1 if (bool(current_app) and app == current_app) else 0

        # Pre-rank sessions synchronously by playback status & current-session match before awaiting
        # any async media-property calls, so a slow/hung background tab cannot stall the active player.
        ranked: list[tuple[tuple[int, int, int], int, dict]] = []
        for idx, s in enumerate(sessions):
            if s is None:
                continue
            try:
                info = s.get_playback_info()
                status = getattr(info, "playback_status", 0)
                rate = _valid_rate(getattr(info, "playback_rate", None))
                app = s.source_app_user_model_id or ""
            except Exception:  # noqa: BLE001
                continue
            if status == _SMTC_PLAYING:
                tier = 3
            elif status in (_SMTC_PAUSED, _SMTC_CHANGING, _SMTC_OPENED):
                tier = 2
            else:
                tier = 1
            cur_bonus = current_match(s, app)
            pref_bonus = 1 if (self._preferred_app and app == self._preferred_app) else 0
            ranked.append(((tier, cur_bonus, pref_bonus), -idx, {"session": s, "app": app, "status": status, "rate": rate}))

        ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
        for _, _, entry in ranked:
            chosen = await self._read_session(entry)
            if chosen is not None:
                self._preferred_app = chosen["app"]
                return chosen
        return None

    def _compute_timeline(self, app: str, track_key: tuple[str, str, str], playing: bool,
                          rate: float, timeline) -> tuple[float | None, float, bool]:
        start_raw = _td_seconds(getattr(timeline, "start_time", None))
        end_raw = _td_seconds(getattr(timeline, "end_time", None))
        pos_raw = _td_seconds(getattr(timeline, "position", None))
        stamp_ts = _utc_timestamp(getattr(timeline, "last_updated_time", None))

        start = max(0.0, start_raw or 0.0)
        end = max(0.0, end_raw or 0.0)
        dur = max(0.0, end - start) if end > start else 0.0
        has_valid_stamp = stamp_ts is not None
        has_timeline = dur > 0.0 or (pos_raw is not None and pos_raw > 0.0) or has_valid_stamp

        prev = self._last_anchor
        same_track = prev is not None and prev[0] == app and prev[1] == track_key
        same_raw = same_track and prev[4] == pos_raw and prev[5] == stamp_ts
        prev_playing = prev[2] if prev is not None else False
        prev_rate = prev[3] if prev is not None else rate
        prev_stale = prev[6] if prev is not None else False

        if not has_timeline:
            self._last_anchor = (app, track_key, playing, rate, pos_raw, stamp_ts, False)
            return None, 0.0, False

        base_pos = max(0.0, (pos_raw or 0.0) - start)
        if has_valid_stamp:
            # If play/pause state or playback rate changed while the timeline anchor (pos, LastUpdatedTime)
            # stayed identical, keep MediaClock's accumulated position rather than extrapolating the old
            # timestamp across pause intervals or retroactively applying the new speed.
            if same_raw and (prev_stale or playing != prev_playing or rate != prev_rate):
                self._last_anchor = (app, track_key, playing, rate, pos_raw, stamp_ts, True)
                return None, dur, True
            pos = base_pos
            if playing:
                now_dt = self._utc_now()
                if now_dt.tzinfo is None:
                    now_dt = now_dt.replace(tzinfo=timezone.utc)
                delta = now_dt.timestamp() - stamp_ts
                if delta > 0.0:
                    if dur == 0.0 and delta > _SMTC_MAX_OPEN_EXTRAPOLATION_S:
                        # Already tracking this open-ended stream: keep MediaClock running instead of
                        # snapping back to base_pos. For a brand-new stale timestamp, seed base_pos once.
                        self._last_anchor = (app, track_key, playing, rate, pos_raw, stamp_ts, True)
                        return (None if same_raw else max(0.0, base_pos)), 0.0, True
                    pos += delta * rate
            if dur > 0.0:
                pos = min(pos, dur)
            self._last_anchor = (app, track_key, playing, rate, pos_raw, stamp_ts, False)
            return max(0.0, pos), dur, True

        # Timeline exists (e.g. dur > 0 or pos_raw > 0) but LastUpdatedTime is uninitialized.
        # Avoid resetting MediaClock back to a static pos_raw on every poll while playing or pausing.
        if same_raw and (playing or prev_playing or prev_stale):
            self._last_anchor = (app, track_key, playing, rate, pos_raw, stamp_ts, True)
            return None, dur, True

        pos = min(base_pos, dur) if dur > 0.0 else base_pos
        self._last_anchor = (app, track_key, playing, rate, pos_raw, stamp_ts, False)
        return max(0.0, pos), dur, True

    async def sample(self, manager):
        chosen = await self._pick_session(manager)
        if chosen is None:
            self._last_anchor = None
            self._artwork_state = None
            return None
        app = chosen["app"]
        title = chosen["title"]
        artist = chosen["artist"]
        album = chosen["album"]
        playing = chosen["status"] == _SMTC_PLAYING
        rate = chosen["rate"]
        track_key = (title, artist, album)

        pos, dur, has_timeline = self._compute_timeline(app, track_key, playing, rate, chosen["timeline"])
        row: dict = {"title": title, "artist": artist, "album": album,
                     "playing": playing, "dur": dur, "pos": pos, "rate": rate,
                     "app": app, "source": "smtc"}

        if _is_netease_app(app) and (elog := self._get_netease_elog()) is not None:
            if has_timeline:
                elog.poll()
            elif (timeline := elog.timeline_for(title, playing)) is not None:
                row["pos"], row["dur"] = timeline
            if picture := elog.album_image(title, artist, album):
                # Internal lookup hint only. MediaClock never forwards this to widgets.
                row["_netease_album_image"] = picture

        art_state = self._artwork_state
        if art_state is None or art_state[0] != app or art_state[1] != track_key:
            attempts, resolved = 0, False
        else:
            _, _, attempts, resolved = art_state

        if not resolved and attempts < _SMTC_THUMB_MAX_ATTEMPTS:
            attempts += 1
            try:
                raw = await self._read_thumbnail(chosen.get("thumbnail"))
            except ImportError:
                raw, resolved = None, True
            if raw:
                row["artwork_bytes"] = raw
                resolved = True
            self._artwork_state = (app, track_key, attempts, resolved)

        return row
