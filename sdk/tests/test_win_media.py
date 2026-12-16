"""Offline tests for Windows SMTC timeline extrapolation, multi-session selection,
MediaClock playback rate, and read-only NetEase Cloud Music 3.x `.elog` parsing."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from neos75screen.live.netease_elog import NetEaseElogReader, decode_elog, encode_elog
from neos75screen.live.platform_win import WindowsMediaSource
from neos75screen.live.providers import ExternalMedia, MediaClock, MediaProvider


EPOCH_1601 = datetime(1601, 1, 1, tzinfo=timezone.utc)


def _session(
    *,
    app: str = "Spotify.exe",
    title: str = "Track A",
    artist: str = "Artist A",
    album: str = "Album A",
    status: int = 4,
    rate: float | None = 1.0,
    start_s: float | None = 0.0,
    end_s: float | None = 180.0,
    pos_s: float | None = 0.0,
    last_updated: datetime | None = None,
    fail_props: bool = False,
):
    props = SimpleNamespace(title=title, artist=artist, album_title=album)
    info = SimpleNamespace(playback_status=status, playback_rate=rate)
    tl = SimpleNamespace(
        start_time=timedelta(seconds=start_s) if start_s is not None else None,
        end_time=timedelta(seconds=end_s) if end_s is not None else None,
        position=timedelta(seconds=pos_s) if pos_s is not None else None,
        last_updated_time=last_updated,
    )

    async def try_get_media_properties_async():
        if fail_props:
            raise OSError("session vanished")
        return props

    return SimpleNamespace(
        source_app_user_model_id=app,
        get_playback_info=lambda: info,
        get_timeline_properties=lambda: tl,
        try_get_media_properties_async=try_get_media_properties_async,
    )


def _manager(sessions, current=None):
    return SimpleNamespace(
        get_sessions=lambda: sessions,
        get_current_session=lambda: current if current is not None else (sessions[0] if sessions else None),
    )


@pytest.mark.parametrize("app,artist,album,expected", [
    ("AppleInc.AppleMusic_winabc!App", "A & B — 海岸", "", ("A & B", "海岸")),
    (r"C:\Music\AppleMusic.exe", "A – 海岸", "海岸", ("A", "海岸")),
    ("Apple Music", "A — B", "Album", ("A — B", "Album")),
    ("Spotify.exe", "A — B", "", ("A — B", "")),
])
def test_apple_music_smtc_metadata(app, artist, album, expected):
    session = _session(app=app, artist=artist, album=album, pos_s=42)
    row = asyncio.run(WindowsMediaSource().sample(_manager([session])))
    assert (row["artist"], row["album"]) == expected
    assert (row["pos"], row["dur"]) == (42, 180)


def test_smtc_extrapolates_fixed_anchor_with_rate_and_no_snapback():
    t0 = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)
    wall = [t0 + timedelta(seconds=30)]
    mono = [100.0]
    src = WindowsMediaSource(utc_now=lambda: wall[0])
    clock = MediaClock(now=lambda: mono[0])

    # Fixed anchor: pos=0 at t0, 2x playback rate -> at t0+30s position is 60s.
    sess = _session(pos_s=0.0, end_s=180.0, rate=2.0, last_updated=t0)
    mgr = _manager([sess])

    for expected in (60.0, 62.0, 64.0):
        row = asyncio.run(src.sample(mgr))
        clock.update(row)
        assert clock.snapshot()["pos"] == pytest.approx(expected)
        mono[0] += 0.5
        assert clock.snapshot()["pos"] == pytest.approx(expected + 1.0)
        wall[0] += timedelta(seconds=1)
        mono[0] += 0.5


def test_smtc_long_extrapolation_beyond_60s_and_clamped_to_duration():
    t0 = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)
    wall = [t0 + timedelta(seconds=150)]
    src = WindowsMediaSource(utc_now=lambda: wall[0])
    sess = _session(pos_s=0.0, end_s=240.0, rate=1.0, last_updated=t0)

    row = asyncio.run(src.sample(_manager([sess])))
    assert row["pos"] == pytest.approx(150.0)
    assert row["dur"] == pytest.approx(240.0)

    wall[0] = t0 + timedelta(seconds=400)
    row = asyncio.run(src.sample(_manager([sess])))
    assert row["pos"] == pytest.approx(240.0)


def test_smtc_nonzero_start_future_stamp_and_unknown_end_with_position():
    t0 = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)
    src = WindowsMediaSource(utc_now=lambda: t0)

    # Non-zero start time: 60..240 -> dur 180, pos 75 -> relative 15.
    row = asyncio.run(src.sample(_manager([
        _session(status=5, start_s=60.0, end_s=240.0, pos_s=75.0, last_updated=t0),
    ])))
    assert row["dur"] == pytest.approx(180.0)
    assert row["pos"] == pytest.approx(15.0)

    # Future timestamp (clock skew) must not produce negative delta.
    row = asyncio.run(src.sample(_manager([
        _session(status=4, start_s=0.0, end_s=180.0, pos_s=10.0, last_updated=t0 + timedelta(seconds=5)),
    ])))
    assert row["pos"] == pytest.approx(10.0)

    # Unknown end_time (0) but valid position (47s) must be preserved.
    row = asyncio.run(src.sample(_manager([
        _session(status=5, start_s=0.0, end_s=0.0, pos_s=47.0, last_updated=t0),
    ])))
    assert row["dur"] == 0.0
    assert row["pos"] == pytest.approx(47.0)


def test_smtc_backward_seek_and_sloppy_pause_freeze():
    t0 = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)
    wall = [t0 + timedelta(seconds=40)]
    mono = [0.0]
    src = WindowsMediaSource(utc_now=lambda: wall[0])
    clock = MediaClock(now=lambda: mono[0])

    # Playing at 40s.
    playing = _session(status=4, pos_s=0.0, end_s=200.0, last_updated=t0)
    clock.update(asyncio.run(src.sample(_manager([playing]))))
    assert clock.snapshot()["pos"] == pytest.approx(40.0)

    # Player pauses WITHOUT updating position or last_updated -> must freeze at 40s across multiple polls.
    sloppy_paused = _session(status=5, pos_s=0.0, end_s=200.0, last_updated=t0)
    clock.update(asyncio.run(src.sample(_manager([sloppy_paused]))))
    assert clock.snapshot()["pos"] == pytest.approx(40.0)
    for _ in range(3):
        wall[0] += timedelta(seconds=1)
        mono[0] += 1.0
        clock.update(asyncio.run(src.sample(_manager([sloppy_paused]))))
        assert clock.snapshot()["pos"] == pytest.approx(40.0)
        assert not clock.snapshot()["playing"]

    # Resuming with same stale anchor continues smoothly from 40s without jumping forward by pause time.
    clock.update(asyncio.run(src.sample(_manager([playing]))))
    mono[0] += 2.0
    assert clock.snapshot()["pos"] == pytest.approx(42.0)

    # Backward seek updates position & timestamp -> jumps back immediately.
    t1 = wall[0]
    seeked = _session(status=4, pos_s=12.0, end_s=200.0, last_updated=t1)
    clock.update(asyncio.run(src.sample(_manager([seeked]))))
    assert clock.snapshot()["pos"] == pytest.approx(12.0)


def test_smtc_unstamped_static_pos_does_not_reset_clock():
    mono = [0.0]
    src = WindowsMediaSource()
    clock = MediaClock(now=lambda: mono[0])

    # Uninitialized 1601 timestamp with static pos=0 and dur=180.
    sess = _session(status=4, pos_s=0.0, end_s=180.0, last_updated=EPOCH_1601)
    clock.update(asyncio.run(src.sample(_manager([sess]))))
    assert clock.snapshot()["pos"] == pytest.approx(0.0)

    mono[0] += 5.0
    clock.update(asyncio.run(src.sample(_manager([sess]))))
    assert clock.snapshot()["pos"] == pytest.approx(5.0)

    # If the player updates pos on seek, MediaClock jumps to the new position.
    seeked = _session(status=4, pos_s=80.0, end_s=180.0, last_updated=EPOCH_1601)
    clock.update(asyncio.run(src.sample(_manager([seeked]))))
    assert clock.snapshot()["pos"] == pytest.approx(80.0)


def test_smtc_multi_session_prefers_playing_and_ignores_vanished_session():
    t0 = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)
    src = WindowsMediaSource(utc_now=lambda: t0)

    paused_browser = _session(app="msedge.exe", title="Paused Video", status=5, end_s=600.0, pos_s=10.0, last_updated=t0)
    broken = _session(app="gone.exe", fail_props=True)
    playing_music = _session(app="QQMusic.exe", title="Active Song", status=4, end_s=210.0, pos_s=30.0, last_updated=t0)

    mgr = _manager([paused_browser, broken, playing_music], current=paused_browser)
    row = asyncio.run(src.sample(mgr))
    assert row["app"] == "QQMusic.exe"
    assert row["title"] == "Active Song"
    assert row["playing"] is True

    # When nothing is playing, fall back to the system current session.
    paused_music = _session(app="QQMusic.exe", title="Active Song", status=5, end_s=210.0, pos_s=30.0, last_updated=t0)
    row2 = asyncio.run(src.sample(_manager([paused_browser, paused_music], current=paused_browser)))
    assert row2["app"] == "msedge.exe"


def test_external_media_rate_validation_and_clock():
    now = [0.0]
    ext = ExternalMedia(now=lambda: now[0])
    ext.push({"title": "Podcast", "playing": True, "pos": 10, "dur": 100, "rate": 1.5})
    now[0] += 4.0
    assert ext.snapshot()["pos"] == pytest.approx(16.0)

    for bad in (0, -1, 17, float("nan"), float("inf"), "1.5"):
        with pytest.raises(ValueError, match="rate"):
            ext.push({"title": "Podcast", "rate": bad})


def _elog_line(uptime_ms: int, wall_dt: datetime, body: str, pid: int = 16784) -> str:
    mmdd = wall_dt.strftime("%m%d")
    hhmmss = wall_dt.strftime("%H%M%S")
    wall_str = wall_dt.strftime("%Y-%m-%d %H:%M:%S")
    return f"[{pid}:1000:{mmdd}/{hhmmss}:{uptime_ms}:INFO:app.cpp(1)] [{wall_str}] 【playing】,{body}\n"


def test_netease_elog_encode_decode_roundtrip():
    sample = '[16784:1:1211/220000:1000:INFO:a.cpp(1)] 【playing】,"测试\\"歌名\\""\n'
    encoded = encode_elog(sample)
    assert encoded != sample.encode("utf-8")
    assert decode_elog(encoded) == sample


def test_netease_album_image_follows_smtc_even_with_a_valid_timeline(tmp_path):
    now = datetime(2026, 12, 11, 22, 0, 0, tzinfo=timezone.utc)
    path = tmp_path / "cloudmusic.elog"
    picture = "https://p3.music.126.net/abcdefghijklmnop/12345.jpg"
    path.write_bytes(encode_elog(
        _elog_line(1000, now, '"playOneTrackInPlayingList",{"picUrl":"playlist","track":{"id":123,'
                   '"name":"Track A","artists":[{"name":"Artist A","picUrl":"artist"}],'
                   '"album":{"name":"Album A","picUrl":"' + picture + '"}}}')
        + _elog_line(1020, now, '"checkPlayPrivilege",{"id":123,"name":"Track A"}')
        + _elog_line(1030, now, '"refreshCurPlaying",{"id":999,"name":"Other","album":{"picUrl":"next"}}')
    ))
    reader = NetEaseElogReader(path, now_wall=now.timestamp, uptime_ms=lambda: 1100)
    source = WindowsMediaSource(utc_now=lambda: now, netease_elog=reader)
    session = _session(app="cloudmusic.exe", last_updated=now, pos_s=42)
    row = asyncio.run(source.sample(_manager([session])))
    assert row["pos"] == 42
    assert row["_netease_album_image"] == picture
    assert not reader.album_image("Track A", "Other artist", "Album A")
    assert not reader.album_image("Track A", "Artist A", "Other album")
    assert not reader.album_image("Other", "", "")
    clock = MediaClock()
    clock.update(row)
    assert "_netease_album_image" not in clock.snapshot()
    other = _session(app="Other.exe", last_updated=now)
    assert "_netease_album_image" not in asyncio.run(source.sample(_manager([other])))


def test_netease_elog_lifecycle_seek_pause_partial_lines_and_rotation(tmp_path: Path):
    elog = tmp_path / "cloudmusic.elog"
    base_dt = datetime(2026, 12, 11, 22, 0, 0)
    wall = [base_dt.timestamp()]
    up = [100_000]

    def append(text: str) -> None:
        with elog.open("ab") as fh:
            fh.write(encode_elog(text))

    # Track 1 played via playOneTrackInPlayingList (nested "track":{...}) + started + state=1
    append(_elog_line(
        100_000, base_dt,
        '"playOneTrackInPlayingList",{"id":"wrapper99","track":{"id":"1001","duration":240000,'
        '"name":"Song \\"One\\"","artists":[{"id":"9","name":"Singer"}],"album":{"id":"8","name":"Alb"}}}',
    ))
    append(_elog_line(
        100_200, base_dt,
        '"native播放资源load完成，开始播放",{"songId":"1001","songDuration":"240000"}',
    ))
    append(_elog_line(100_250, base_dt, '"native播放state",1,"1001_ABCDEF"'))

    reader = NetEaseElogReader(elog, now_wall=lambda: wall[0], uptime_ms=lambda: up[0])
    wall[0] = base_dt.timestamp() + 30.2
    up[0] = 130_200
    assert reader.timeline_for('Song "One"', True) == pytest.approx((30.0, 240.0))

    # Title mismatch rejects stale timeline.
    assert reader.timeline_for("Completely Different Song", True) is None

    # Pause at +30.2s, advance 20s -> position stays frozen at 30.0s.
    append(_elog_line(130_200, base_dt + timedelta(seconds=30), '"native播放state",2,"1001_ABCDEF"'))
    wall[0] = base_dt.timestamp() + 50.2
    up[0] = 150_200
    assert reader.timeline_for('Song "One"', False) == pytest.approx((30.0, 240.0))

    # Seek to 125.5s split across two incremental writes (half-line carry test) + resume.
    seek_bytes = encode_elog(
        _elog_line(150_200, base_dt + timedelta(seconds=50), '"setPlayingPosition",125.5')
        + _elog_line(150_200, base_dt + timedelta(seconds=50), '"native播放state",1,"1001_ABCDEF"')
    )
    split = len(seek_bytes) // 2
    with elog.open("ab") as fh:
        fh.write(seek_bytes[:split])
    reader.poll()
    with elog.open("ab") as fh:
        fh.write(seek_bytes[split:])
    wall[0] = base_dt.timestamp() + 60.2
    up[0] = 160_200
    assert reader.timeline_for('Song "One"', True) == pytest.approx((135.5, 240.0))

    # refreshCurPlaying / nativePlay metadata for next song must NOT reset current song's anchor.
    append(_elog_line(
        160_200, base_dt + timedelta(seconds=60),
        '"refreshCurPlaying",{"id":"2002","duration":180000,"name":"Song Two","artists":[{"id":"1","name":"B"}]}',
    ))
    assert reader.timeline_for('Song "One"', True) == pytest.approx((135.5, 240.0))

    # When Song Two actually starts, pending_meta is promoted cleanly.
    append(_elog_line(165_000, base_dt + timedelta(seconds=65), '"native播放资源load完成，开始播放",{"songId":"2002"}'))
    wall[0] = base_dt.timestamp() + 70.0
    up[0] = 170_000
    assert reader.timeline_for("Song Two", True) == pytest.approx((5.0, 180.0))

    # Log truncation / rotation reloads cleanly.
    elog.write_bytes(encode_elog(
        _elog_line(175_000, base_dt + timedelta(seconds=75),
                   '"native播放资源load完成，开始播放",{"songId":"3003","songDuration":200000}')
    ))
    wall[0] = base_dt.timestamp() + 85.0
    up[0] = 185_000
    assert reader.timeline_for("Daily Recommend Song", True) == pytest.approx((10.0, 200.0))
    # Untitled started track must not bleed across an SMTC track change before elog flushes.
    assert reader.timeline_for("Next Unflushed Song", True) is None

    # App exit clears state.
    append(_elog_line(186_000, base_dt + timedelta(seconds=86), '{"actionId":"exitApp"}'))
    assert reader.timeline_for("Daily Recommend Song", False) is None


def test_netease_elog_wall_clock_fallback_on_uptime_drift(tmp_path: Path):
    elog = tmp_path / "cloudmusic.elog"
    base_dt = datetime(2026, 12, 11, 22, 0, 0)
    elog.write_bytes(encode_elog(
        _elog_line(10_000, base_dt, '"native播放资源load完成，开始播放",{"songId":"99","songDuration":300000}')
    ))
    # Simulate 60s clock drift / hibernate mismatch between uptime and wall clock -> falls back to wall_s.
    reader = NetEaseElogReader(
        elog,
        now_wall=lambda: base_dt.timestamp() + 25.0,
        uptime_ms=lambda: 95_000,  # would imply 85s elapsed vs 25s wall -> > 5s drift
    )
    assert reader.timeline_for("Track", True) == pytest.approx((25.0, 300.0))


def test_windows_media_source_enriches_stock_netease_but_respects_smtc_plugin(tmp_path: Path):
    t0 = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)
    elog = tmp_path / "cloudmusic.elog"
    local_dt = datetime(2026, 12, 11, 20, 0, 0)
    elog.write_bytes(encode_elog(
        _elog_line(
            50_000, local_dt,
            '"playOneTrackInPlayingList",{"id":"0","track":{"id":"42","duration":216802,"name":"晴天"}}',
        )
        + _elog_line(50_100, local_dt, '"native播放资源load完成，开始播放",{"songId":"42","songDuration":216802}')
        + _elog_line(50_150, local_dt, '"native播放state",1,"42_XYZ"')
    ))
    reader = NetEaseElogReader(
        elog,
        now_wall=lambda: local_dt.timestamp() + 80.1,
        uptime_ms=lambda: 130_100,
    )
    src = WindowsMediaSource(utc_now=lambda: t0 + timedelta(seconds=10), netease_elog=reader)

    # Stock NetEase (empty SMTC timeline, 1601 timestamp) -> enriched from elog.
    stock_ncm = _session(
        app="cloudmusic.exe", title="晴天", artist="周杰伦", status=4,
        start_s=None, end_s=None, pos_s=None, last_updated=EPOCH_1601,
    )
    row = asyncio.run(src.sample(_manager([stock_ncm])))
    assert row["dur"] == pytest.approx(216.802)
    assert row["pos"] == pytest.approx(80.0)
    assert row["source"] == "smtc"

    # Plugin-enhanced NetEase (e.g. InfLink-rs reports valid SMTC timeline) -> SMTC wins directly.
    plugin_ncm = _session(
        app="cloudmusic.exe", title="晴天", artist="周杰伦", status=4,
        start_s=0.0, end_s=216.8, pos_s=100.0, last_updated=t0,
    )
    row2 = asyncio.run(src.sample(_manager([plugin_ncm])))
    assert row2["dur"] == pytest.approx(216.8)
    assert row2["pos"] == pytest.approx(110.0)


def test_smtc_resume_and_rate_change_without_new_anchor_do_not_jump():
    t0 = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)
    wall = [t0]
    mono = [0.0]
    src = WindowsMediaSource(utc_now=lambda: wall[0])
    clock = MediaClock(now=lambda: mono[0])

    # Player pauses with an explicit fresh anchor at pos=30s, stamp=t0.
    paused = _session(status=5, pos_s=30.0, end_s=200.0, rate=1.0, last_updated=t0)
    clock.update(asyncio.run(src.sample(_manager([paused]))))
    assert clock.snapshot()["pos"] == pytest.approx(30.0)

    # 60 seconds pass while paused; player resumes WITHOUT refreshing pos/last_updated.
    wall[0] = t0 + timedelta(seconds=60)
    mono[0] = 60.0
    resumed = _session(status=4, pos_s=30.0, end_s=200.0, rate=1.0, last_updated=t0)
    clock.update(asyncio.run(src.sample(_manager([resumed]))))
    assert clock.snapshot()["pos"] == pytest.approx(30.0)  # must NOT jump to 90s!
    mono[0] = 65.0
    assert clock.snapshot()["pos"] == pytest.approx(35.0)

    # New track plays at 1x for 20s, then user switches to 2x WITHOUT player refreshing timestamp.
    t1 = wall[0]
    wall[0] = t1 + timedelta(seconds=20)
    mono[0] = 85.0
    track2_1x = _session(title="Track B", status=4, pos_s=0.0, end_s=200.0, rate=1.0, last_updated=t1)
    clock.update(asyncio.run(src.sample(_manager([track2_1x]))))
    assert clock.snapshot()["pos"] == pytest.approx(20.0)

    track2_2x = _session(title="Track B", status=4, pos_s=0.0, end_s=200.0, rate=2.0, last_updated=t1)
    clock.update(asyncio.run(src.sample(_manager([track2_2x]))))
    assert clock.snapshot()["pos"] == pytest.approx(20.0)  # must NOT retroactively jump to 40s!
    mono[0] = 88.0
    assert clock.snapshot()["pos"] == pytest.approx(26.0)


def test_smtc_changing_beats_stopped_and_hung_background_session_does_not_block():
    t0 = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)
    src = WindowsMediaSource(utc_now=lambda: t0)

    # WinRT status: Changing=2 must outrank Stopped=3.
    stopped = _session(app="old.exe", title="Old Stopped", status=3, end_s=100.0, pos_s=0.0, last_updated=t0)
    changing = _session(app="active.exe", title="Loading Next", status=2, end_s=100.0, pos_s=0.0, last_updated=t0)
    row = asyncio.run(src.sample(_manager([stopped, changing], current=changing)))
    assert row["app"] == "active.exe"

    # A paused background session whose async metadata read hangs forever must never be awaited
    # when a higher-priority playing session succeeds.
    async def hang_forever():
        await asyncio.sleep(60)
        return SimpleNamespace(title="Never", artist="", album_title="")

    hung_bg = _session(app="hung.exe", status=5)
    hung_bg.try_get_media_properties_async = hang_forever
    playing = _session(app="player.exe", title="Now Playing", status=4, end_s=180.0, pos_s=10.0, last_updated=t0)
    row2 = asyncio.run(src.sample(_manager([hung_bg, playing], current=hung_bg)))
    assert row2["app"] == "player.exe"
    assert row2["title"] == "Now Playing"


def test_smtc_open_ended_stream_past_24h_does_not_reset_to_zero():
    t0 = datetime(2026, 12, 10, 0, 0, 0, tzinfo=timezone.utc)
    wall = [t0 + timedelta(seconds=86399)]
    mono = [0.0]
    src = WindowsMediaSource(utc_now=lambda: wall[0])
    clock = MediaClock(now=lambda: mono[0])

    stream = _session(title="24/7 Radio", status=4, end_s=0.0, pos_s=0.0, last_updated=t0)
    clock.update(asyncio.run(src.sample(_manager([stream]))))
    assert clock.snapshot()["pos"] == pytest.approx(86399.0)

    # Cross the 86400s mark: must keep ticking instead of snapping back to 0.
    wall[0] = t0 + timedelta(seconds=86405)
    mono[0] = 6.0
    clock.update(asyncio.run(src.sample(_manager([stream]))))
    assert clock.snapshot()["pos"] == pytest.approx(86405.0)


def test_netease_elog_review_edge_cases(tmp_path: Path):
    elog = tmp_path / "cloudmusic.elog"
    base_dt = datetime(2026, 12, 11, 22, 0, 0)
    wall = [base_dt.timestamp()]
    up = [100_000]

    # 1. Exact title vs prefix trap ("光年" != "光年之外") + explicit suffix ("光年 (Live)" == "光年").
    elog.write_bytes(encode_elog(
        _elog_line(100_000, base_dt,
                   '"playOneTrackInPlayingList",{"id":"0","track":{"id":"1001","duration":200000,"name":"光年"}}',
                   pid=16784)
        + _elog_line(100_100, base_dt,
                     '"native播放资源load完成，开始播放",{"songId":"1001","songDuration":200000}', pid=16784)
        + _elog_line(100_150, base_dt, '"native播放state",1,"1001_AA"', pid=16784)
    ))
    reader = NetEaseElogReader(elog, now_wall=lambda: wall[0], uptime_ms=lambda: up[0], max_scan_bytes=8192)
    wall[0] = base_dt.timestamp() + 10.1
    up[0] = 110_100
    assert reader.timeline_for("光年", True) == pytest.approx((10.0, 200.0))
    assert reader.timeline_for("光年 (Live)", True) == pytest.approx((10.0, 200.0))
    assert reader.timeline_for("光年之外", True) is None

    # 2. Stale pause callback for old song 1001 after song 2002 starts must NOT freeze song 2002.
    with elog.open("ab") as fh:
        fh.write(encode_elog(
            _elog_line(110_200, base_dt + timedelta(seconds=10),
                       '"native播放资源load完成，开始播放",{"songId":"2002","songDuration":180000}', pid=16784)
            + _elog_line(110_250, base_dt + timedelta(seconds=10), '"native播放state",2,"1001_AA"', pid=16784)
        ))
    wall[0] = base_dt.timestamp() + 20.2
    up[0] = 120_200
    assert reader.timeline_for("Track B", True) == pytest.approx((10.0, 180.0))

    # 3. Process exit logged by another PID (99999) for playback PID (16784) must clear state.
    with elog.open("ab") as fh:
        fh.write(encode_elog(
            _elog_line(120_300, base_dt + timedelta(seconds=20), 'Process 16784 exited', pid=99999)
        ))
    assert reader.timeline_for("Track B", False) is None

    # 4. In-place log replacement with size >= previous offset must be detected via boundary fingerprint.
    prev_size = elog.stat().st_size
    pad = _elog_line(125_000, base_dt + timedelta(seconds=25), '"noop","' + "x" * 120 + '"', pid=16784)
    new_content = (pad * ((prev_size // len(pad)) + 2)) + _elog_line(
        130_000, base_dt + timedelta(seconds=30),
        '"native播放资源load完成，开始播放",{"songId":"3003","songDuration":150000}', pid=16784,
    )
    elog.write_bytes(encode_elog(new_content))
    assert elog.stat().st_size >= prev_size
    wall[0] = base_dt.timestamp() + 35.0
    up[0] = 135_000
    assert reader.timeline_for("Rotated Track", True) == pytest.approx((5.0, 150.0))

    # 5. Backlog exceeding max_scan_bytes (8192) re-tails cleanly and finds latest track.
    with elog.open("ab") as fh:
        fh.write(encode_elog(pad * 80))
        fh.write(encode_elog(_elog_line(
            140_000, base_dt + timedelta(seconds=40),
            '"native播放资源load完成，开始播放",{"songId":"4004","songDuration":190000}', pid=16784,
        )))
    wall[0] = base_dt.timestamp() + 47.0
    up[0] = 147_000
    assert reader.timeline_for("After Big Backlog", True) == pytest.approx((7.0, 190.0))
