"""Calendar feed provider: OS system calendar first (Windows WinRT/Outlook, macOS EventKit) + RFC 5545 .ics.

RFC 5545 parsing, timezone handling, and RRULE/EXDATE/RECURRENCE-ID expansion are delegated
to `icalendar`, `recurring-ical-events`, `x-wr-timezone`, and `tzdata`.
"""
from __future__ import annotations

import base64
import calendar as _pycal
import copy
import datetime as _dt
import json
import re
import subprocess
import sys
import time
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import icalendar
import recurring_ical_events
import x_wr_timezone
from icalendar import vDuration
from icalendar.parser import Contentlines

from ._provider_util import http_get_bytes, parse_choice, parse_str
from .capabilities import PollingFeedProvider
from .feeds import FeedHub

HTTP_TIMEOUT_S = 8.0
SYSTEM_TIMEOUT_S = 5.0
MAX_ICS_BYTES = 5 * 1024 * 1024
MAX_LOCAL_ICS_BYTES = 10 * 1024 * 1024
MAX_URL_CHARS = 2048
MAX_TITLE_CHARS = 80
MAX_PLACE_CHARS = 60
MAX_ITEMS = 12

LOCAL_CHECK_INTERVAL_S = 30.0
SYSTEM_REFRESH_INTERVAL_S = 180.0
URL_REFRESH_INTERVAL_S = 600.0
BACKOFF_STEPS_S: tuple[float, ...] = (60.0, 120.0, 300.0, 600.0)
UPCOMING_PAST_GRACE_S = 5 * 60
UPCOMING_HORIZON_DAYS = 14

VALID_SOURCES = ("auto", "system", "ics")

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_SPACE_RE = re.compile(r"[\r\n\t\s]+")
_UNESCAPE_RE = re.compile(r"\\([\\,;nN])")
_VTIMEZONE_SUB_RE = re.compile(r"BEGIN:(?:STANDARD|DAYLIGHT)\r?\n[\s\S]*?END:(?:STANDARD|DAYLIGHT)")


class CalendarError(RuntimeError):
    """Recoverable calendar fetch or parse error."""


@dataclass(frozen=True)
class CalendarEvent:
    """One concrete calendar occurrence."""

    start: _dt.datetime
    end: _dt.datetime
    title: str
    place: str = ""
    all_day: bool = False


@dataclass
class _SysCache:
    next_due: float = 0.0
    failures: int = 0
    status: str = "unknown"
    events: list[CalendarEvent] = field(default_factory=list)
    has_cache: bool = False
    updated_at: float | None = None
    error: str | None = None


@dataclass
class _IcsCache:
    target: str = ""
    next_due: float = 0.0
    failures: int = 0
    sig: tuple[int, int] | None = None
    text: str | None = None
    updated_at: float | None = None
    stale: bool = False
    error: str | None = None


def _local_tz(wall_now: float) -> _dt.tzinfo:
    return _dt.datetime.fromtimestamp(wall_now).astimezone().tzinfo or _dt.timezone.utc


def _clean_field(text: str, max_len: int) -> str:
    return _SPACE_RE.sub(" ", text).strip()[:max_len]


def _backoff(failures: int) -> float:
    return BACKOFF_STEPS_S[min(max(0, failures - 1), len(BACKOFF_STEPS_S) - 1)]


def _month_window(now_dt: _dt.datetime) -> tuple[_dt.datetime, _dt.datetime]:
    """Return `[start_of_prev_month, end_of_next_month]` in `now_dt`'s timezone."""
    tz = now_dt.tzinfo or _dt.timezone.utc
    prev_year, prev_month = (now_dt.year - 1, 12) if now_dt.month == 1 else (now_dt.year, now_dt.month - 1)
    next_year, next_month = (now_dt.year + 1, 1) if now_dt.month == 12 else (now_dt.year, now_dt.month + 1)
    last_day = _pycal.monthrange(next_year, next_month)[1]
    return (
        _dt.datetime(prev_year, prev_month, 1, 0, 0, 0, tzinfo=tz),
        _dt.datetime(next_year, next_month, last_day, 23, 59, 59, tzinfo=tz),
    )


def _grid_42_bounds(now_dt: _dt.datetime) -> tuple[_dt.date, _dt.date]:
    """Return `(first_day, last_day)` inclusive for `neos_calendar.html`'s 42-day Monday-first grid."""
    first = _dt.date(now_dt.year, now_dt.month, 1)
    grid_start = first - _dt.timedelta(days=first.weekday())
    return grid_start, grid_start + _dt.timedelta(days=41)


# --- RFC 5545 .ics parsing (powered by icalendar + recurring-ical-events) ------------------------

def unfold_ics_lines(text: str) -> list[str]:
    """Unfold RFC 5545 folded lines via `icalendar.parser.Contentlines`."""
    return [line for line in Contentlines.from_ical(text.lstrip("\ufeff")) if line]


def unescape_ics_text(text: str) -> str:
    """Decode RFC 5545 text escapes (`\\,`, `\\;`, `\\n`/`\\N`, `\\\\`)."""
    return _UNESCAPE_RE.sub(lambda m: "\n" if m.group(1) in ("n", "N") else m.group(1), text)


def parse_ics_duration(raw: str) -> _dt.timedelta | None:
    """Parse an RFC 5545 DURATION value via `icalendar.vDuration`."""
    try:
        val = vDuration.from_ical(raw.strip())
    except ValueError:
        return None
    return val if isinstance(val, _dt.timedelta) else None


def _patch_minimal_vtimezone(text: str) -> str:
    """Fill mandatory DTSTART/TZOFFSETFROM on minimal VTIMEZONE blocks so dateutil.tzical accepts them."""
    def _fix(match: re.Match[str]) -> str:
        lines = match.group(0).splitlines()
        upper = [ln.upper() for ln in lines]
        extras: list[str] = []
        if not any(ln.startswith("DTSTART") for ln in upper):
            extras.append("DTSTART:19700101T000000")
        if not any(ln.startswith("TZOFFSETFROM:") for ln in upper):
            to_val = next((ln.split(":", 1)[1].strip() for ln in lines if ln.upper().startswith("TZOFFSETTO:")), None)
            if to_val:
                extras.append(f"TZOFFSETFROM:{to_val}")
        return match.group(0) if not extras else "\r\n".join([lines[0], *extras, *lines[1:]])

    return _VTIMEZONE_SUB_RE.sub(_fix, text)


def _to_aware_datetime(val: Any, tz: _dt.tzinfo) -> tuple[_dt.datetime | None, bool]:
    if isinstance(val, _dt.datetime):
        return (val if val.tzinfo is not None else val.replace(tzinfo=tz)), False
    if isinstance(val, _dt.date):
        return _dt.datetime(val.year, val.month, val.day, tzinfo=tz), True
    return None, False


def parse_ics_events(
    text: str,
    window_start: _dt.datetime,
    window_end: _dt.datetime,
    *,
    local_tz: _dt.tzinfo | None = None,
) -> list[CalendarEvent]:
    """Parse RFC 5545 `.ics` text and expand occurrences overlapping `[window_start, window_end]`."""
    tz = local_tz or window_start.tzinfo or _dt.timezone.utc
    cleaned = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    if not cleaned.strip():
        return []
    try:
        cal = icalendar.Calendar.from_ical(_patch_minimal_vtimezone(cleaned))
    except Exception:  # noqa: BLE001 - malformed feed degrades cleanly
        return []
    try:
        cal = x_wr_timezone.to_standard(cal)
    except Exception:  # noqa: BLE001
        pass
    try:
        expanded = recurring_ical_events.of(cal, skip_bad_series=True).between(window_start, window_end)
    except Exception:  # noqa: BLE001
        return []

    events: list[CalendarEvent] = []
    for ev in expanded:
        if str(ev.get("STATUS") or "").strip().upper() == "CANCELLED":
            continue
        raw_start = ev.get("DTSTART")
        start_dt, all_day = _to_aware_datetime(raw_start.dt, tz) if raw_start is not None else (None, False)
        if start_dt is None:
            continue

        end_dt: _dt.datetime | None = None
        if (raw_end := ev.get("DTEND")) is not None:
            end_dt, _ = _to_aware_datetime(raw_end.dt, tz)
        elif (raw_dur := ev.get("DURATION")) is not None and isinstance(raw_dur.dt, _dt.timedelta):
            end_dt = start_dt + raw_dur.dt
        end_dt = max(start_dt, end_dt or (start_dt + (_dt.timedelta(days=1) if all_day else _dt.timedelta())))
        if end_dt < window_start or start_dt > window_end:
            continue

        title = _clean_field(str(ev.get("SUMMARY") or ""), MAX_TITLE_CHARS) or "未命名日程"
        place = _clean_field(str(ev.get("LOCATION") or ""), MAX_PLACE_CHARS)
        events.append(CalendarEvent(start=start_dt, end=end_dt, title=title, place=place, all_day=all_day))

    events.sort(key=lambda e: (e.start.timestamp(), e.end.timestamp(), e.title))
    return events


def build_calendar_payload(events: list[CalendarEvent], now_dt: _dt.datetime, *, source: str) -> dict[str, Any]:
    """Project `CalendarEvent` occurrences into the `calendar` feed value shape."""
    tz = now_dt.tzinfo or _dt.timezone.utc
    grid_start, grid_end = _grid_42_bounds(now_dt)
    min_start_ms = int(round((now_dt - _dt.timedelta(seconds=UPCOMING_PAST_GRACE_S)).timestamp() * 1000))
    max_start_ms = int(round((now_dt + _dt.timedelta(days=UPCOMING_HORIZON_DAYS)).timestamp() * 1000))

    days_set: set[str] = set()
    raw_items: list[tuple[int, str, dict[str, Any]]] = []
    seen_items: set[tuple[int, str, str, int]] = set()

    for ev in events:
        start_local = ev.start.astimezone(tz)
        end_local = max(start_local, ev.end.astimezone(tz))
        first_day = start_local.date()
        last_day = (end_local - _dt.timedelta(seconds=1)).date() if end_local > start_local else first_day
        cur_day, stop_day = max(first_day, grid_start), min(last_day, grid_end)
        while cur_day <= stop_day:
            days_set.add(cur_day.strftime("%Y-%m-%d"))
            cur_day += _dt.timedelta(days=1)

        start_ms = int(round(start_local.timestamp() * 1000))
        if min_start_ms <= start_ms <= max_start_ms:
            title = _clean_field(ev.title, MAX_TITLE_CHARS) or "未命名日程"
            place = _clean_field(ev.place, MAX_PLACE_CHARS)
            minutes = 0 if ev.all_day else max(0, int(round((end_local - start_local).total_seconds() / 60.0)))
            dedup_key = (start_ms, title, place, minutes)
            if dedup_key not in seen_items:
                seen_items.add(dedup_key)
                raw_items.append((start_ms, title, {"start": start_ms, "title": title, "place": place, "minutes": minutes}))

    raw_items.sort(key=lambda row: (row[0], row[1]))
    return {"source": source, "days": sorted(days_set), "items": [row[2] for row in raw_items[:MAX_ITEMS]]}


# --- OS system calendar readers ------------------------------------------------------------------

_WINDOWS_CALENDAR_PS = r"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$startMs = [int64]__START_MS__
$endMs = [int64]__END_MS__
$startDto = [DateTimeOffset]::FromUnixTimeMilliseconds($startMs).ToLocalTime()
$endDto = [DateTimeOffset]::FromUnixTimeMilliseconds($endMs).ToLocalTime()
$span = $endDto - $startDto
if ($span.TotalSeconds -le 0) { $span = [TimeSpan]::FromDays(1) }

$events = New-Object System.Collections.ArrayList
$hasStore = $false
$permRequired = $false

# 1. Windows WinRT AppointmentManager (silent read-only query, zero UI dialogs).
try {
    Add-Type -AssemblyName System.Runtime.WindowsRuntime
    [Windows.ApplicationModel.Appointments.AppointmentManager, Windows.ApplicationModel.Appointments, ContentType=WindowsRuntime] | Out-Null
    [Windows.ApplicationModel.Appointments.AppointmentStoreAccessType, Windows.ApplicationModel.Appointments, ContentType=WindowsRuntime] | Out-Null
    [Windows.ApplicationModel.Appointments.AppointmentStore, Windows.ApplicationModel.Appointments, ContentType=WindowsRuntime] | Out-Null
    [Windows.ApplicationModel.Appointments.AppointmentCalendar, Windows.ApplicationModel.Appointments, ContentType=WindowsRuntime] | Out-Null
    [Windows.ApplicationModel.Appointments.Appointment, Windows.ApplicationModel.Appointments, ContentType=WindowsRuntime] | Out-Null
    $asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
        $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
    })[0]
    function Invoke-WinRtAwait($WinRtTask, $ResultType) {
        $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
        $netTask = $asTask.Invoke($null, @($WinRtTask))
        if (-not $netTask.Wait(3000)) { throw 'winrt timeout' }
        return $netTask.Result
    }
    $store = Invoke-WinRtAwait ([Windows.ApplicationModel.Appointments.AppointmentManager]::RequestStoreAsync([Windows.ApplicationModel.Appointments.AppointmentStoreAccessType]::AllCalendarsReadOnly)) ([Windows.ApplicationModel.Appointments.AppointmentStore])
    if ($null -ne $store) {
        $calListType = [System.Collections.Generic.IReadOnlyList`1].MakeGenericType([Windows.ApplicationModel.Appointments.AppointmentCalendar])
        $cals = Invoke-WinRtAwait ($store.FindAppointmentCalendarsAsync()) $calListType
        if ($null -ne $cals -and $cals.Count -gt 0) {
            $hasStore = $true
            $apptListType = [System.Collections.Generic.IReadOnlyList`1].MakeGenericType([Windows.ApplicationModel.Appointments.Appointment])
            $appts = Invoke-WinRtAwait ($store.FindAppointmentsAsync($startDto, $span)) $apptListType
            if ($null -ne $appts) {
                foreach ($a in $appts) {
                    if ($a.IsCanceledMeeting) { continue }
                    $sMs = [int64]$a.StartTime.ToUnixTimeMilliseconds()
                    $eMs = [int64]$a.StartTime.Add($a.Duration).ToUnixTimeMilliseconds()
                    if ($eMs -lt $sMs) { $eMs = $sMs }
                    [void]$events.Add(@{
                        start_ms = $sMs
                        end_ms = $eMs
                        title = [string]($a.Subject)
                        place = [string]($a.Location)
                        all_day = [bool]($a.AllDay)
                    })
                }
            }
        }
    }
} catch {
    $msg = [string]$_.Exception.Message
    if ($_.Exception -is [System.UnauthorizedAccessException] -or $msg -match 'Access is denied|Unauthorized') {
        $permRequired = $true
    }
}

# 2. Classic Outlook COM via GetActiveObject ONLY when Outlook is already running (never launches Outlook).
try {
    $outlook = [System.Runtime.InteropServices.Marshal]::GetActiveObject('Outlook.Application')
    if ($null -ne $outlook) {
        $ns = $outlook.GetNamespace('MAPI')
        $folder = $ns.GetDefaultFolder(9)
        if ($null -ne $folder) {
            $hasStore = $true
            $items = $folder.Items
            $items.IncludeRecurrences = $true
            $items.Sort('[Start]')
            $startStr = $startDto.LocalDateTime.ToString('g')
            $endStr = $endDto.LocalDateTime.ToString('g')
            $restricted = $items.Restrict("[Start] <= '$endStr' AND [End] >= '$startStr'")
            $limit = 0
            foreach ($item in $restricted) {
                $limit++
                if ($limit -gt 250) { break }
                try {
                    $mStatus = [int]$item.MeetingStatus
                    if ($mStatus -eq 5 -or $mStatus -eq 7) { continue }
                    $sDto = [DateTimeOffset]([DateTime]$item.Start)
                    $eDto = [DateTimeOffset]([DateTime]$item.End)
                    $sMs = [int64]$sDto.ToUnixTimeMilliseconds()
                    $eMs = [int64]$eDto.ToUnixTimeMilliseconds()
                    if ($eMs -lt $sMs) { $eMs = $sMs }
                    [void]$events.Add(@{
                        start_ms = $sMs
                        end_ms = $eMs
                        title = [string]($item.Subject)
                        place = [string]($item.Location)
                        all_day = [bool]($item.AllDayEvent)
                    })
                } catch {}
            }
        }
    }
} catch {}

$status = if ($hasStore) { 'ok' } elseif ($permRequired) { 'permission_required' } else { 'unavailable' }
$out = @{ status = $status; events = @($events) }
Write-Output ($out | ConvertTo-Json -Depth 4 -Compress)
"""


def _run_json_helper(cmd: list[str], *, creationflags: int = 0) -> dict[str, Any]:
    unavailable: dict[str, Any] = {"status": "unavailable", "events": []}
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=SYSTEM_TIMEOUT_S, creationflags=creationflags)
    except (OSError, subprocess.TimeoutExpired):
        return unavailable
    raw = proc.stdout.decode("utf-8", errors="replace").strip() if proc.returncode == 0 else ""
    if not raw:
        return unavailable
    try:
        data = json.loads(raw.splitlines()[-1])
    except ValueError:
        return unavailable
    return data if isinstance(data, dict) else unavailable


def _read_windows_system_calendar(window_start: _dt.datetime, window_end: _dt.datetime) -> dict[str, Any]:
    script = (
        _WINDOWS_CALENDAR_PS
        .replace("__START_MS__", str(int(round(window_start.timestamp() * 1000))))
        .replace("__END_MS__", str(int(round(window_end.timestamp() * 1000))))
    )
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    return _run_json_helper(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _read_macos_system_calendar(window_start: _dt.datetime, window_end: _dt.datetime) -> dict[str, Any]:
    try:
        from . import platform_mac
        helper = platform_mac.helper_path()
    except Exception:  # noqa: BLE001
        return {"status": "unavailable", "events": []}
    if helper is None:
        return {"status": "unavailable", "events": []}
    return _run_json_helper([
        str(helper), "calendar",
        "--start", f"{window_start.timestamp():.3f}",
        "--end", f"{window_end.timestamp():.3f}",
    ])


def default_system_calendar_reader(window_start: _dt.datetime, window_end: _dt.datetime) -> dict[str, Any]:
    """Read OS system calendar events without prompting UI dialogs."""
    if sys.platform == "win32":
        return _read_windows_system_calendar(window_start, window_end)
    if sys.platform == "darwin":
        return _read_macos_system_calendar(window_start, window_end)
    return {"status": "unavailable", "events": []}


def _coerce_event_time(dt_val: Any, ms_val: Any, local_tz: _dt.tzinfo) -> _dt.datetime | None:
    if isinstance(dt_val, _dt.datetime):
        return dt_val if dt_val.tzinfo is not None else dt_val.replace(tzinfo=local_tz)
    if ms_val is None and isinstance(dt_val, (int, float)) and not isinstance(dt_val, bool):
        ms_val = dt_val
    if isinstance(ms_val, (int, float)) and not isinstance(ms_val, bool):
        try:
            return _dt.datetime.fromtimestamp(float(ms_val) / 1000.0, tz=local_tz)
        except (OSError, OverflowError, ValueError):
            return None
    if isinstance(dt_val, str) and dt_val.strip():
        try:
            parsed = _dt.datetime.fromisoformat(dt_val.strip().replace("Z", "+00:00"))
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=local_tz)
        except ValueError:
            return None
    return None


def _coerce_system_events(raw_events: Any, local_tz: _dt.tzinfo) -> list[CalendarEvent]:
    if not isinstance(raw_events, list):
        return []
    out: list[CalendarEvent] = []
    for row in raw_events:
        if isinstance(row, CalendarEvent):
            out.append(row)
            continue
        if not isinstance(row, Mapping):
            continue
        start_dt = _coerce_event_time(row.get("start"), row.get("start_ms"), local_tz)
        if start_dt is None:
            continue
        all_day = bool(row.get("all_day", False))
        end_dt = _coerce_event_time(row.get("end"), row.get("end_ms"), local_tz)
        if end_dt is None:
            mins = row.get("minutes")
            if isinstance(mins, (int, float)) and not isinstance(mins, bool) and mins >= 0:
                end_dt = start_dt + _dt.timedelta(minutes=float(mins))
            else:
                end_dt = start_dt + (_dt.timedelta(days=1) if all_day else _dt.timedelta())
        title = _clean_field(str(row.get("title") or ""), MAX_TITLE_CHARS) or "未命名日程"
        place = _clean_field(str(row.get("place") or ""), MAX_PLACE_CHARS)
        out.append(CalendarEvent(start=start_dt, end=max(start_dt, end_dt), title=title, place=place, all_day=all_day))
    return out


def _default_ics_fetch(url: str) -> bytes:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise CalendarError("日历订阅地址格式无效")
    return http_get_bytes(
        url, timeout=HTTP_TIMEOUT_S, max_bytes=MAX_ICS_BYTES,
        accept="text/calendar, text/plain;q=0.9, */*;q=0.1",
        error_cls=CalendarError, label="日历订阅", include_reason=False,
    )


def _decode_ics(raw: bytes | str) -> str:
    if isinstance(raw, str):
        return raw
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("utf-8", errors="replace")


# --- CalendarProvider ----------------------------------------------------------------------------

class CalendarProvider(PollingFeedProvider):
    """Privacy-sensitive calendar provider: OS system calendar first, with ICS URL & local .ics fallback."""

    name = "calendar"
    title = "日程日历"
    description = "优先读取系统日历，也支持订阅地址或本地 .ics 日历文件，展示月历圆点与下一场会议倒计时。"
    topic_prefix = "calendar"
    opt_in = False
    privacy_sensitive = True
    _worker_name = "neos75-calendar"
    _worker_max_wait = 30.0

    def __init__(
        self,
        hub: FeedHub,
        *,
        cache_root: Path | None = None,
        log: Callable[[str], None] | None = None,
        fetcher: Callable[[str], bytes | str] | None = None,
        system_reader: Callable[[_dt.datetime, _dt.datetime], Mapping[str, Any]] | None = None,
        now: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(hub, cache_root=cache_root, log=log, now=now, wall=wall)
        self._fetcher: Callable[[str], bytes | str] = fetcher or _default_ics_fetch
        self._system_reader = system_reader or default_system_calendar_reader
        self._backend: str | None = None
        self._purge_needed = False
        self._purge_private_caches_io_locked()

    def _purge_private_caches_io_locked(self) -> None:
        """Reset all in-memory-only private calendar caches (never written to disk)."""
        self._sys = _SysCache()
        self._url = _IcsCache()
        self._file = _IcsCache()
        self._next_project_due = 0.0

    def default_config(self) -> dict[str, Any]:
        return {"enabled": True, "source": "auto", "ics_url": "", "ics_path": ""}

    def validate_config(self, raw: Mapping[str, Any]) -> dict[str, Any]:
        cfg = super().validate_config(raw)
        cfg["source"] = parse_choice(raw, "source", cfg["source"], VALID_SOURCES)
        if "ics_url" in raw:
            url = parse_str(raw, "ics_url", cfg["ics_url"], max_len=MAX_URL_CHARS)
            if url:
                if _CTRL_RE.search(url) or any(ch.isspace() for ch in url):
                    raise ValueError("ics_url 不能包含空白或控制字符")
                parsed = urllib.parse.urlsplit(url)
                if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
                    raise ValueError("ics_url 必须以 http:// 或 https:// 开头并包含有效主机名")
            cfg["ics_url"] = url
        if "ics_path" in raw:
            raw_path = parse_str(raw, "ics_path", cfg["ics_path"], strip=False)
            if _CTRL_RE.search(raw_path):
                raise ValueError("ics_path 不能包含控制字符")
            cfg["ics_path"] = raw_path.strip()
        return cfg

    def status(self) -> dict[str, Any]:
        info = super().status()
        with self._lock:
            info["backend"] = self._backend
        return info

    def _is_unconfigured_ics(self, cfg: Mapping[str, Any]) -> bool:
        return cfg["source"] == "ics" and not cfg["ics_url"] and not cfg["ics_path"]

    def configure(self, config: Mapping[str, Any]) -> None:
        validated = self.validate_config(config)
        clear_state: str | None = None
        should_wake = False
        with self._lock:
            prev = dict(self._config)
            self._config = dict(validated)
            self._generation += 1
            if validated["ics_url"] != prev.get("ics_url"):
                self._url = _IcsCache()
            if validated["ics_path"] != prev.get("ics_path"):
                self._file = _IcsCache()
            if validated["source"] != prev.get("source"):
                self._sys.next_due = self._url.next_due = self._file.next_due = 0.0
            self._next_project_due = 0.0

            if not validated["enabled"]:
                self._state, self._error, self._backend = "disabled", None, None
                clear_state, should_wake = "disabled", True
            else:
                if self._state == "disabled":
                    self._state, self._error = "idle", None
                if self._is_unconfigured_ics(validated):
                    self._state, self._error, self._backend = "empty", None, None
                    clear_state = "empty"
                elif self._active_keys and not self._closed:
                    self._ensure_worker_locked()
                    should_wake = True

        if clear_state is not None:
            self.hub.clear_provider("calendar", state=clear_state)
        if should_wake:
            self._wake.set()

    def sync_cycle_topics(self, cycle_keys: set[str]) -> None:
        clear_state: str | None = None
        should_wake = try_purge_now = False
        with self._lock:
            enabled, _, matched = self._sync_cycle_locked(cycle_keys)
            if not enabled or not matched:
                self._generation += 1
                self._purge_needed = try_purge_now = should_wake = True
                self._backend = None
                if enabled:
                    self._state, self._error = "idle", None
                    clear_state = "empty"

        if try_purge_now and self._io_lock.acquire(blocking=False):
            try:
                with self._lock:
                    should_clear = self._purge_needed and not self._cycle_keys
                    if should_clear:
                        self._purge_needed = False
                if should_clear:
                    self._purge_private_caches_io_locked()
            finally:
                self._io_lock.release()
        if clear_state is not None:
            self.hub.clear_provider("calendar", state=clear_state)
        if should_wake:
            self._wake.set()

    def sync_subscriptions(self, active_keys: set[str]) -> None:
        clear_empty = should_wake = False
        with self._lock:
            enabled, prev_active, matched = self._sync_active_locked(active_keys)
            if not enabled:
                self._backend = None
                should_wake = True
            elif matched and not self._closed:
                if not prev_active:
                    self._next_project_due = 0.0
                if self._is_unconfigured_ics(self._config):
                    self._state, self._error, self._backend = "empty", None, None
                    clear_empty = True
                else:
                    self._ensure_worker_locked()
                    should_wake = True
            else:
                should_wake = True

        if clear_empty:
            self.hub.clear_provider("calendar", state="empty")
        if should_wake:
            self._wake.set()

    def refresh(self) -> None:
        """Immediately reload configured calendar sources and publish."""
        with self._lock:
            if self._closed or not self._is_enabled_locked():
                return
            self._sys.next_due = self._url.next_due = self._file.next_due = self._next_project_due = 0.0
            self._file.sig = None
        self.poll_due(force=True)
        self._wake.set()

    def _worker_step(self) -> None:
        self.poll_due(force=False)

    def _worker_next_wait_locked(self) -> float:
        source = self._config["source"]
        dues: list[float] = []
        if source in ("auto", "system"):
            dues.append(self._sys.next_due)
        if source in ("auto", "ics"):
            if self._config["ics_url"]:
                dues.append(self._url.next_due)
            if self._config["ics_path"]:
                dues.append(self._file.next_due)
        if self._next_project_due > 0:
            dues.append(self._next_project_due)
        return (min(dues) - self._now()) if dues else self._worker_max_wait

    def poll_due(self, *, force: bool = False) -> None:
        """Refresh due calendar sources and publish projected events without holding `self._lock` during I/O."""
        with self._io_lock:
            with self._lock:
                need_purge = self._purge_needed
                self._purge_needed = False
                if self._closed or not self._is_enabled_locked() or (not force and self._cycle_enforced and not self._cycle_keys):
                    if need_purge:
                        self._purge_private_caches_io_locked()
                    return
                cfg, gen, now_mono, now_wall = copy.deepcopy(self._config), self._generation, self._now(), self._wall()
            if need_purge:
                self._purge_private_caches_io_locked()

            source, ics_url, ics_path = cfg["source"], cfg["ics_url"], cfg["ics_path"]
            tz = _local_tz(now_wall)
            now_dt = _dt.datetime.fromtimestamp(now_wall, tz=tz)
            window_start, window_end = _month_window(now_dt)

            if self._is_unconfigured_ics(cfg):
                self._commit(gen, state="empty")
                return

            if source in ("auto", "system") and (force or now_mono >= self._sys.next_due):
                self._poll_system(window_start, window_end, tz)
            if source in ("auto", "ics") and ics_url and (force or now_mono >= self._url.next_due or self._url.target != ics_url):
                self._poll_ics_url(ics_url)
            if source in ("auto", "ics") and ics_path and (force or now_mono >= self._file.next_due or self._file.target != ics_path):
                self._poll_ics_file(ics_path)
            if force or now_mono >= self._next_project_due or self._next_project_due == 0.0:
                self._project_and_publish(gen, cfg, now_dt, window_start, window_end, tz)

            with self._lock:
                post_purge = self._purge_needed and not self._cycle_keys
                if post_purge:
                    self._purge_needed = False
            if post_purge:
                self._purge_private_caches_io_locked()

    def _poll_system(self, window_start: _dt.datetime, window_end: _dt.datetime, tz: _dt.tzinfo) -> None:
        now_mono, now_wall = self._now(), self._wall()
        try:
            raw = self._system_reader(window_start, window_end)
            if not isinstance(raw, Mapping):
                raise CalendarError("系统日历读取返回格式无效")
            status = str(raw.get("status") or "unavailable").strip().lower()
            if status == "ok":
                self._sys = _SysCache(
                    next_due=now_mono + SYSTEM_REFRESH_INTERVAL_S,
                    status="ok",
                    events=_coerce_system_events(raw.get("events", []), tz),
                    has_cache=True,
                    updated_at=now_wall,
                )
            elif status == "permission_required":
                self._sys = _SysCache(
                    next_due=now_mono + SYSTEM_REFRESH_INTERVAL_S,
                    status="permission_required",
                    error=str(raw.get("error") or "需要系统日历权限"),
                )
            elif status == "unavailable":
                self._sys = _SysCache(next_due=now_mono + SYSTEM_REFRESH_INTERVAL_S, status="unavailable")
            else:
                raise CalendarError(str(raw.get("error") or "系统日历读取失败"))
        except Exception as exc:  # noqa: BLE001
            self._sys.failures += 1
            self._sys.status = "error"
            self._sys.error = str(exc) or "系统日历读取失败"
            self._sys.next_due = self._now() + _backoff(self._sys.failures)
            self.log(f"system calendar read failed: {self._sys.error}")

    def _poll_ics_url(self, ics_url: str) -> None:
        now_mono, now_wall = self._now(), self._wall()
        try:
            self._url = _IcsCache(
                target=ics_url,
                next_due=now_mono + URL_REFRESH_INTERVAL_S,
                text=_decode_ics(self._fetcher(ics_url)),
                updated_at=now_wall,
            )
        except Exception as exc:  # noqa: BLE001
            self._url.failures += 1
            self._url.error = str(exc) if isinstance(exc, CalendarError) else "日历订阅拉取失败"
            self._url.stale = self._url.target == ics_url and self._url.text is not None
            self._url.next_due = self._now() + _backoff(self._url.failures)
            self.log(f"calendar URL fetch failed: {self._url.error}")

    def _poll_ics_file(self, ics_path: str) -> None:
        now_mono, now_wall = self._now(), self._wall()
        next_due = now_mono + LOCAL_CHECK_INTERVAL_S
        try:
            stat = Path(ics_path).stat()
            if stat.st_size > MAX_LOCAL_ICS_BYTES:
                raise CalendarError("本地 .ics 文件过大")
            sig = (stat.st_mtime_ns, stat.st_size)
            if self._file.target == ics_path and self._file.sig == sig and self._file.text is not None:
                self._file.next_due, self._file.error = next_due, None
                return
            self._file = _IcsCache(
                target=ics_path,
                next_due=next_due,
                sig=sig,
                text=_decode_ics(Path(ics_path).read_bytes()),
                updated_at=now_wall,
            )
        except (OSError, CalendarError) as exc:
            err = str(exc) if isinstance(exc, CalendarError) else "无法读取本地 .ics 日历文件"
            self._file = _IcsCache(target=ics_path, next_due=next_due, error=err)
            self.log(f"calendar local .ics {'rejected: ' + err if isinstance(exc, CalendarError) else 'read failed'}")

    def _project_and_publish(
        self,
        generation: int,
        cfg: Mapping[str, Any],
        now_dt: _dt.datetime,
        window_start: _dt.datetime,
        window_end: _dt.datetime,
        tz: _dt.tzinfo,
    ) -> None:
        source_mode, ics_url, ics_path = cfg["source"], cfg["ics_url"], cfg["ics_path"]
        self._next_project_due = self._now() + LOCAL_CHECK_INTERVAL_S
        use_system, use_ics = source_mode in ("auto", "system"), source_mode in ("auto", "ics")

        sys_connected = use_system and self._sys.status == "ok"
        sys_stale = use_system and self._sys.status == "error" and self._sys.has_cache
        sys_events = list(self._sys.events) if (sys_connected or sys_stale) else []

        url_events: list[CalendarEvent] = []
        file_events: list[CalendarEvent] = []
        url_connected = url_stale = file_connected = False
        ics_errors: list[str] = []

        if use_ics and ics_url:
            if self._url.target == ics_url and self._url.text is not None:
                url_events = parse_ics_events(self._url.text, window_start, window_end, local_tz=tz)
                url_stale, url_connected = self._url.stale, not self._url.stale
                if url_stale and self._url.error:
                    ics_errors.append(self._url.error)
            elif self._url.error:
                ics_errors.append(self._url.error)

        if use_ics and ics_path:
            if self._file.target == ics_path and self._file.text is not None:
                file_events = parse_ics_events(self._file.text, window_start, window_end, local_tz=tz)
                file_connected = True
            elif self._file.error:
                ics_errors.append(self._file.error)

        ics_connected = url_connected or file_connected
        any_live, any_stale = sys_connected or ics_connected, sys_stale or url_stale

        if any_live or any_stale:
            if source_mode in ("ics", "system"):
                payload_source = source_mode
            elif (sys_connected or sys_stale) and (sys_events or not (ics_connected or url_stale)):
                payload_source = "system"
            else:
                payload_source = "ics" if (ics_connected or url_stale) else "system"

            if payload_source == "system":
                active_backend: str | None = "system"
            elif (url_connected or url_stale) and (url_events or not file_connected or not file_events):
                active_backend = "ics_url"
            else:
                active_backend = "ics_path" if file_connected else None

            payload = build_calendar_payload([*sys_events, *url_events, *file_events], now_dt, source=payload_source)
            is_stale = (not any_live and any_stale) or (payload_source == "ics" and url_stale and not ics_connected)
            error_text = self._sys.error if (is_stale and sys_stale and not url_stale) else (ics_errors[0] if ics_errors else None)
            updated_candidates = [
                t for t in (
                    self._sys.updated_at if (sys_connected or sys_stale) else None,
                    self._url.updated_at if (use_ics and ics_url and self._url.text is not None) else None,
                    self._file.updated_at if (use_ics and ics_path and self._file.text is not None) else None,
                ) if t is not None
            ]
            self._commit(
                generation,
                value=payload,
                state="stale" if is_stale else "ready",
                updated_at=max(updated_candidates) if updated_candidates else self._wall(),
                error=error_text,
                backend=active_backend,
            )
            return

        if use_system and self._sys.status == "permission_required":
            self._commit(generation, state="permission_required", error=self._sys.error or "需要系统日历权限")
        elif ics_errors:
            self._commit(generation, state="error", error=ics_errors[0])
        elif use_system and self._sys.status == "error":
            self._commit(generation, state="error", error=self._sys.error or "系统日历读取失败")
        else:
            self._commit(generation, state="empty")

    def _commit(
        self,
        generation: int,
        *,
        value: dict[str, Any] | None = None,
        state: str,
        updated_at: float | None = None,
        error: str | None = None,
        backend: str | None = None,
    ) -> None:
        with self._lock:
            if self._closed or not self._is_enabled_locked() or self._generation != generation:
                return
            self._state, self._error, self._backend = state, error, (backend if value is not None else None)
        if value is None:
            self.hub.clear_provider("calendar", state=state, error=error)
        else:
            self.hub.publish_provider(
                "calendar", value, state=state, stale=(state == "stale"), updated_at=updated_at, error=error
            )


def apply(ctx):
    return ctx.create(CalendarProvider)
