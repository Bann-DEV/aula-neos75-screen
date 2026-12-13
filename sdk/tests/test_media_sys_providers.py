"""Tests for AudioEndpointProvider, LyricsProvider, TypingProvider, and knobpress keyless pulse."""
from __future__ import annotations

import inspect
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from neos75screen import knobpress
from neos75screen.live.audio_endpoint import (
    AudioEndpointProvider,
    WindowsAudioEndpointSession,
    read_windows_audio_endpoint,
)
from neos75screen.live.capabilities import FeedProvider, ProviderManager
from neos75screen.live.feeds import FeedHub
from neos75screen.live.lyrics_provider import (
    LyricsProvider,
    _pick_netease_song_id,
    fetch_netease_lyrics,
    load_local_lrc,
    parse_lrc,
)
from neos75screen.live.typing_provider import TypingProvider


def _wait_until(predicate, timeout: float = 2.5, step: float = 0.01) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return bool(predicate())


# ---------------------------------------------------------------------------
# AudioEndpointProvider
# ---------------------------------------------------------------------------

def test_audio_endpoint_config_demand_polling_and_disable() -> None:
    hub = FeedHub()
    calls = 0
    state_lock = threading.Lock()
    current: dict[str, Any] = {"muted": True, "volume": 63.6, "output": "  Studio USB  "}

    def reader() -> dict[str, Any]:
        nonlocal calls
        with state_lock:
            calls += 1
            return dict(current)

    provider = AudioEndpointProvider(hub, interval=0.05, reader=reader)
    try:
        assert isinstance(provider, FeedProvider)
        assert provider.name == "audio"
        assert provider.topic_prefix == "audio"
        assert provider.opt_in is False
        assert provider.privacy_sensitive is False
        assert provider.default_config() == {"enabled": True}

        with pytest.raises(ValueError):
            provider.validate_config({"enabled": "yes"})  # type: ignore[dict-item]
        with pytest.raises(ValueError):
            provider.validate_config({"unknown": 1})

        # Idle while unsubscribed: never polls.
        time.sleep(0.12)
        assert calls == 0
        assert provider.status()["state"] == "idle"

        # Subscribing starts demand-driven polling and normalizes payload.
        provider.sync_subscriptions({"audio"})
        assert _wait_until(lambda: hub.get("audio")["state"] == "ready")
        env = hub.get("audio")
        assert env["value"] == {"muted": True, "volume": 64, "output": "Studio USB"}

        # Updates propagate on subsequent polls (including None mute & clamped volume).
        with state_lock:
            current = {"muted": None, "volume": 120, "output": "Monitor Out"}
        assert _wait_until(lambda: hub.get("audio")["value"] == {"muted": None, "volume": 100, "output": "Monitor Out"})

        # Unsubscribing stops polling cleanly.
        provider.sync_subscriptions(set())
        settled = calls
        time.sleep(0.15)
        assert calls == settled
        assert provider.status()["state"] == "idle"

        # Disabling clears feed with state="disabled" and refuses polling.
        provider.configure({"enabled": False})
        assert hub.get("audio")["state"] == "disabled"
        assert hub.get("audio")["value"] is None
        provider.sync_subscriptions({"audio"})
        time.sleep(0.1)
        assert calls == settled
        assert provider.status()["state"] == "disabled"

        # Refresh when disabled is a no-op; re-enabling without subscription still allows one-shot refresh.
        assert provider.status()["active_keys"] == []
        provider.refresh()
        assert calls == settled
        provider.sync_subscriptions(set())
        provider.configure({"enabled": True})
        provider.refresh()
        assert calls == settled + 1
        assert hub.get("audio")["state"] == "ready"
    finally:
        provider.close()


def test_audio_endpoint_recovers_from_reader_errors() -> None:
    hub = FeedHub()
    fail = [True]

    def reader() -> dict[str, Any]:
        if fail[0]:
            raise RuntimeError("transient COM failure")
        return {"muted": False, "volume": 42, "output": "Headphones"}

    provider = AudioEndpointProvider(hub, interval=0.05, reader=reader)
    try:
        provider.sync_subscriptions({"audio"})
        assert _wait_until(lambda: provider.status()["state"] == "error")
        assert "transient COM failure" in (provider.status()["error"] or "")

        fail[0] = False
        assert _wait_until(lambda: hub.get("audio")["state"] == "ready")
        assert hub.get("audio")["value"] == {"muted": False, "volume": 42, "output": "Headphones"}
        assert provider.status()["error"] is None
    finally:
        provider.close()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Core Audio COM smoke test")
def test_audio_endpoint_windows_real_com_smoke() -> None:
    reading = read_windows_audio_endpoint()
    assert set(reading.keys()) == {"muted", "volume", "output"}
    assert reading["muted"] is None or isinstance(reading["muted"], bool)
    assert reading["volume"] is None or (isinstance(reading["volume"], int) and 0 <= reading["volume"] <= 100)
    assert isinstance(reading["output"], str)

    # Repeated polls in a single MTA session must not crash or leak COM references.
    with WindowsAudioEndpointSession() as session:
        for _ in range(5):
            sample = session.read()
            assert set(sample.keys()) == {"muted", "volume", "output"}

    # End-to-end provider smoke with real Windows backend.
    hub = FeedHub()
    provider = AudioEndpointProvider(hub, interval=0.1)
    try:
        provider.sync_subscriptions({"audio"})
        assert _wait_until(lambda: hub.get("audio")["state"] == "ready", timeout=3.0)
        val = hub.get("audio")["value"]
        assert isinstance(val, dict)
        assert set(val.keys()) == {"muted", "volume", "output"}
    finally:
        provider.close()


# ---------------------------------------------------------------------------
# LyricsProvider & LRC parser
# ---------------------------------------------------------------------------

def test_parse_lrc_timestamps_offset_multi_tags_and_bilingual() -> None:
    lrc = "\ufeff" + "\n".join([
        "[ti:Test Song]",
        "[ar:Test Artist]",
        "[offset:+500]",
        "[00:00.20]Opening line",
        "[00:12.00][01:20.500]Chorus <00:12.40>line",
        "[00:12.00][01:20.500]副歌译文",
        "[00:25]Plain mmss",
        "[00:30.00]   ",
    ])
    lines = parse_lrc(lrc)
    assert lines == [
        {"t": 0.0, "text": "Opening line", "trans": ""},
        {"t": 11.5, "text": "Chorus line", "trans": "副歌译文"},
        {"t": 24.5, "text": "Plain mmss", "trans": ""},
        {"t": 80.0, "text": "Chorus line", "trans": "副歌译文"},
    ]

    # Negative offset delays timestamps; separate tlyric merges within 0.25s.
    main_lrc = "[offset:-250]\n[00:10.00]Line one\n[00:20.00]Line two\n"
    tlyric = "[00:10.15]第一行\n[00:20.80]太远不匹配\n"
    merged = parse_lrc(main_lrc, tlyric)
    assert merged == [
        {"t": 10.25, "text": "Line one", "trans": "第一行"},
        {"t": 20.25, "text": "Line two", "trans": ""},
    ]

    # Line count is capped at 400.
    huge = "\n".join(f"[{i // 60:02d}:{i % 60:02d}.00]Line {i}" for i in range(450))
    assert len(parse_lrc(huge)) == 400


def test_lyrics_provider_local_lrc_and_path_safety(tmp_path: Path) -> None:
    # Local .lrc files: artist - title, title - artist, title fallback, and GB18030 encoding.
    (tmp_path / "Low Tide - Aerial.lrc").write_text(
        "[00:05.00]Wave line\n[00:05.00]海浪译文\n",
        encoding="utf-8",
    )
    (tmp_path / "Solo Track.lrc").write_bytes("[00:02.00]中文歌词\n".encode("gb18030"))
    # File outside lyrics_dir must never be reachable via traversal in track title.
    secret = tmp_path.parent / "outside.lrc"
    secret.write_text("[00:01.00]SECRET\n", encoding="utf-8")
    try:
        assert load_local_lrc(str(tmp_path), "../outside", "") is None
        assert load_local_lrc(str(tmp_path), "Solo Track", "") == [{"t": 2.0, "text": "中文歌词", "trans": ""}]

        online_calls = 0

        def fake_online(title: str, artist: str):
            nonlocal online_calls
            online_calls += 1
            return ("[00:01.00]Online fallback", None)

        hub = FeedHub()
        provider = LyricsProvider(hub, online_fetcher=fake_online)
        try:
            provider.configure({"enabled": True, "lyrics_dir": str(tmp_path), "online": True})
            provider.sync_subscriptions({"lyrics"})
            provider.on_media_track({"has_media": True, "title": "Aerial", "artist": "Low Tide"})
            assert _wait_until(lambda: hub.get("lyrics")["state"] == "ready")
            val = hub.get("lyrics")["value"]
            assert val == {
                "title": "Aerial",
                "artist": "Low Tide",
                "lines": [{"t": 5.0, "text": "Wave line", "trans": "海浪译文"}],
            }
            assert online_calls == 0  # Local file short-circuited online lookup.
        finally:
            provider.close()
    finally:
        secret.unlink(missing_ok=True)


def test_lyrics_provider_track_switch_immediate_clear_and_stale_discard() -> None:
    hub = FeedHub()
    slow_started = threading.Event()
    release_slow = threading.Event()
    calls: list[tuple[str, str]] = []

    def fake_online(title: str, artist: str):
        calls.append((title, artist))
        if title == "Track A":
            return ("[00:01.00]Alpha", None)
        if title == "Track B":
            slow_started.set()
            release_slow.wait(timeout=3.0)
            return ("[00:01.00]Stale Beta", None)
        if title == "Track C":
            return ("[00:02.00]Gamma", "[00:02.05]伽马")
        return None

    provider = LyricsProvider(hub, online_fetcher=fake_online)
    try:
        provider.sync_subscriptions({"lyrics"})

        # 1. Track A resolves and publishes.
        provider.on_media_track({"has_media": True, "title": "Track A", "artist": "Art"})
        assert _wait_until(lambda: hub.get("lyrics")["state"] == "ready")
        assert hub.get("lyrics")["value"]["title"] == "Track A"
        assert hub.get("lyrics")["value"]["lines"][0]["text"] == "Alpha"

        # 2. Switch to slow Track B: Track A's lyrics MUST clear immediately!
        provider.on_media_track({"has_media": True, "title": "Track B", "artist": "Art"})
        env_after_switch = hub.get("lyrics")
        assert env_after_switch["state"] == "empty"
        assert env_after_switch["value"] is None
        assert slow_started.wait(timeout=2.0)

        # 3. Switch to fast Track C before Track B completes -> Track C publishes cleanly.
        provider.on_media_track({"has_media": True, "title": "Track C", "artist": "Art"})
        assert _wait_until(lambda: hub.get("lyrics")["state"] == "ready")
        assert hub.get("lyrics")["value"] == {
            "title": "Track C",
            "artist": "Art",
            "lines": [{"t": 2.0, "text": "Gamma", "trans": "伽马"}],
        }

        # 4. Unblock slow Track B -> stale result MUST be discarded!
        release_slow.set()
        time.sleep(0.1)
        assert hub.get("lyrics")["value"]["title"] == "Track C"
        assert hub.get("lyrics")["value"]["lines"][0]["text"] == "Gamma"

        # 5. Switching back to cached Track A hits LRU cache without another online fetch.
        before_calls = len(calls)
        provider.on_media_track({"has_media": True, "title": "Track A", "artist": "Art"})
        assert hub.get("lyrics")["state"] == "ready"
        assert hub.get("lyrics")["value"]["title"] == "Track A"
        assert len(calls) == before_calls

        # 6. Stopping playback clears lyrics immediately.
        provider.on_media_track({"has_media": False, "title": "", "artist": ""})
        assert hub.get("lyrics")["state"] == "empty"
        assert hub.get("lyrics")["value"] is None
    finally:
        release_slow.set()
        provider.close()


def test_lyrics_provider_config_validation_online_off_and_error_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    hub = FeedHub()
    calls = 0
    should_fail = [True]

    def flaky_online(title: str, artist: str):
        nonlocal calls
        calls += 1
        if should_fail[0]:
            raise TimeoutError("simulated timeout")
        return ("[00:03.00]Recovered", None)

    provider = LyricsProvider(hub, online_fetcher=flaky_online)
    try:
        with pytest.raises(ValueError):
            provider.validate_config({"lyrics_dir": "bad\npath"})
        with pytest.raises(ValueError):
            provider.validate_config({"online": "yes"})  # type: ignore[dict-item]
        with pytest.raises(ValueError):
            provider.validate_config({"extra": 1})

        # online=False never invokes online_fetcher.
        provider.configure({"enabled": True, "lyrics_dir": "", "online": False})
        provider.sync_subscriptions({"lyrics"})
        provider.on_media_track({"has_media": True, "title": "Offline Song", "artist": "Art"})
        assert _wait_until(lambda: provider.status()["state"] == "empty")
        assert calls == 0

        # Enable online -> transient error must not crash or permanently cache.
        provider.configure({"enabled": True, "lyrics_dir": "", "online": True})
        assert _wait_until(lambda: calls == 1 and provider.status()["error"] is not None)
        assert hub.get("lyrics")["state"] == "empty"

        # Refresh retries cleanly and publishes once backend recovers.
        should_fail[0] = False
        provider.refresh()
        assert _wait_until(lambda: hub.get("lyrics")["state"] == "ready")
        assert hub.get("lyrics")["value"]["lines"] == [{"t": 3.0, "text": "Recovered", "trans": ""}]
        assert provider.status()["error"] is None

        # Disabling clears lyrics to state="disabled".
        provider.configure({"enabled": False})
        assert hub.get("lyrics")["state"] == "disabled"
        assert hub.get("lyrics")["value"] is None
    finally:
        provider.close()

    # NetEase JSON selection and lyric extraction (mocked HTTP, offline).
    assert _pick_netease_song_id(
        [
            {"id": 10, "name": "Other", "artists": [{"name": "Someone"}]},
            {"id": 20, "name": "Blue Night", "artists": [{"name": "Low Tide"}]},
        ],
        "Blue Night",
        "Low Tide",
    ) == 20
    # Unrelated titles (e.g. browser videos) must NEVER match a 0-score or weak-prefix candidate.
    assert _pick_netease_song_id(
        [
            {"id": 1327413883, "name": "奔跑吧蜗牛", "artists": [{"name": "杨烁"}]},
            {"id": 1903421918, "name": "奔跑吧兄弟", "artists": [{"name": "王浩"}]},
            {"id": 1882077171, "name": "奔跑吧!", "artists": [{"name": "Mike 曾比特"}]},
        ],
        "奔跑吧！老牧师！",
        "",
    ) is None
    # Known artist must match — reject same-title songs from unrelated artists.
    assert _pick_netease_song_id(
        [{"id": 30, "name": "Stay", "artists": [{"name": "Rihanna"}]}],
        "Stay",
        "Random Uploader",
    ) is None
    # Multi-artist strings prefer the original vocal track over piano/cover variants.
    assert _pick_netease_song_id(
        [
            {"id": 41, "name": "千里之外 (钢琴版) [原唱: 周杰伦 feat. 费玉清]", "artists": [{"name": "贵族钢琴轻音乐"}]},
            {"id": 42, "name": "千里之外", "artists": [{"name": "周杰伦"}, {"name": "费玉清"}]},
        ],
        "千里之外",
        "周杰伦 / 费玉清",
    ) == 42
    # Bracketed edition suffix still matches the original studio track with matching artist.
    assert _pick_netease_song_id(
        [
            {"id": 51, "name": "晴天 (钢琴曲)", "artists": [{"name": "周杰伦"}]},
            {"id": 52, "name": "晴天", "artists": [{"name": "周杰伦"}]},
        ],
        "晴天 (Live)",
        "周杰伦",
    ) == 52
    # Without artist metadata, require an exact non-instrumental title match.
    assert _pick_netease_song_id(
        [
            {"id": 61, "name": "青花瓷 (钢琴版)", "artists": [{"name": "轻音乐"}]},
            {"id": 62, "name": "青花瓷", "artists": [{"name": "周杰伦"}]},
        ],
        "青花瓷",
        "",
    ) == 62

    import json

    class _FakeResp:
        status = 200

        def __init__(self, payload: dict[str, Any]) -> None:
            self._data = json.dumps(payload).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return None

        def read(self, _limit: int = -1) -> bytes:
            return self._data

    lyric_payload: dict[str, Any] = {
        "lrc": {"lyric": "[00:05.00]Hello"},
        "tlyric": {"lyric": "[00:05.00]你好"},
    }

    def fake_urlopen(req, timeout=5.0):
        url = req.full_url
        if "/api/search/get" in url:
            return _FakeResp({"result": {"songs": [{"id": 99, "name": "Tide", "artists": [{"name": "Band"}]}]}})
        return _FakeResp(lyric_payload)

    monkeypatch.setattr("neos75screen.live.lyrics_provider.urllib.request.urlopen", fake_urlopen)
    fetched = fetch_netease_lyrics("Tide", "Band")
    assert fetched == ("[00:05.00]Hello", "[00:05.00]你好")
    # NetEase instrumental / nolyric placeholder must resolve to None (no lyrics).
    lyric_payload.clear()
    lyric_payload.update({"nolyric": True, "lrc": {"lyric": "[00:00.00]纯音乐，请欣赏"}})
    assert fetch_netease_lyrics("Tide", "Band") is None
    lyric_payload.clear()
    lyric_payload.update({"lrc": {"lyric": "[99:00.00]纯音乐，请欣赏"}})
    assert fetch_netease_lyrics("Tide", "Band") is None


def test_lyrics_provider_lru_cache_eviction_at_64_tracks() -> None:
    hub = FeedHub()
    provider = LyricsProvider(hub, online_fetcher=lambda t, a: (f"[00:01.00]{t}", None))
    try:
        with provider._lock:
            for i in range(70):
                provider._put_cache_locked(("art", f"song-{i}"), [{"t": 1.0, "text": f"song-{i}", "trans": ""}])
            assert len(provider._cache) == 64
            assert ("art", "song-0") not in provider._cache
            assert ("art", "song-5") not in provider._cache
            assert ("art", "song-6") in provider._cache
            assert ("art", "song-69") in provider._cache
    finally:
        provider.close()


# ---------------------------------------------------------------------------
# TypingProvider & knobpress privacy-safe keyless pulse
# ---------------------------------------------------------------------------

class _FakePulseHook:
    def __init__(self, on_pulse) -> None:
        self.on_pulse = on_pulse
        self.started = False
        self.stopped = False

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True


def test_typing_provider_opt_in_math_decay_midnight_and_privacy() -> None:
    mono = [100.0]
    day = [(2026, 12, 13)]
    hooks: list[_FakePulseHook] = []

    def make_hook(on_pulse) -> _FakePulseHook:
        h = _FakePulseHook(on_pulse)
        hooks.append(h)
        return h

    hub = FeedHub()
    provider = TypingProvider(
        hub,
        now=lambda: mono[0],
        local_date=lambda: day[0],
        decay_interval=0.05,
        pulse_hook_factory=make_hook,
    )
    try:
        # Privacy & opt-in invariants.
        assert isinstance(provider, FeedProvider)
        assert provider.name == "typing"
        assert provider.opt_in is True
        assert provider.privacy_sensitive is True
        assert provider.default_config() == {"enabled": False}
        assert len(inspect.signature(provider.record_keypress).parameters) == 0

        # Disabled by default: state="disabled", ignores pulses, no hook installed.
        assert hub.get("typing")["state"] == "disabled"
        assert hub.get("typing")["value"] is None
        provider.sync_subscriptions({"typing"})
        provider.record_keypress()
        assert hooks == []
        assert hub.get("typing")["state"] == "disabled"
        assert provider._today_count == 0
        assert len(provider._window) == 0

        # Enable while subscribed -> starts hook and publishes zeroed ready stats.
        provider.configure({"enabled": True})
        assert len(hooks) == 1 and hooks[0].started and not hooks[0].stopped
        assert hub.get("typing")["state"] == "ready"
        assert hub.get("typing")["value"] == {"wpm": 0, "peak": 0, "count": 0, "streak_s": 0}

        # Type 50 keys over 2 seconds: WPM = round(50 * 6 / 5) = 60.
        for i in range(50):
            mono[0] = 100.0 + (2.0 * i / 49.0)
            hooks[0].on_pulse()
        val = hub.get("typing")["value"]
        assert val == {"wpm": 60, "peak": 60, "count": 50, "streak_s": 2}

        # Type 28 more keys at t=104.0 (78 in 10s window): WPM = round(78 * 6 / 5) = 94.
        mono[0] = 104.0
        for _ in range(28):
            provider.record_keypress()
        val = hub.get("typing")["value"]
        assert val == {"wpm": 94, "peak": 94, "count": 78, "streak_s": 4}

        # Verify zero key codes or characters are stored anywhere in the window deque.
        assert all(isinstance(item, float) for item in provider._window)

        # Idle for 3s (<= 5s): streak continues, still non-zero WPM.
        mono[0] = 107.0
        provider.tick()
        val = hub.get("typing")["value"]
        assert val["wpm"] == 94 and val["streak_s"] == 7 and val["peak"] == 94 and val["count"] == 78

        # Idle past 5s (> 5s since last keypress at 104.0): automatic decay thread sets WPM & streak to 0!
        mono[0] = 109.5
        assert _wait_until(lambda: hub.get("typing")["value"]["wpm"] == 0, timeout=1.0)
        val = hub.get("typing")["value"]
        assert val == {"wpm": 0, "peak": 94, "count": 78, "streak_s": 0}

        # Midnight calendar date change resets count & peak cleanly.
        day[0] = (2026, 12, 14)
        mono[0] = 110.0
        provider.tick()
        assert hub.get("typing")["value"] == {"wpm": 0, "peak": 0, "count": 0, "streak_s": 0}

        # Unsubscribing stops the pulse hook and suppresses publishing.
        provider.sync_subscriptions(set())
        assert hooks[0].stopped
        rev_before = hub.get("typing")["rev"]
        provider.record_keypress()
        assert hub.get("typing")["rev"] == rev_before

        # Disabling clears topic to state="disabled" and ignores subsequent pulses.
        provider.configure({"enabled": False})
        assert hub.get("typing")["state"] == "disabled"
        assert hub.get("typing")["value"] is None
        count_before = provider._today_count
        provider.record_keypress()
        assert provider._today_count == count_before
    finally:
        provider.close()


def test_knobpress_key_pulse_filter_ignores_injected_and_keyup() -> None:
    # Physical keydown / syskeydown allowed.
    assert knobpress.should_emit_key_pulse(0x0100, 0) is True
    assert knobpress.should_emit_key_pulse(0x0104, 0) is True
    assert knobpress.should_emit_key_pulse(0x0100, 0x01) is True  # LLKHF_EXTENDED physical key
    # Injected (SendInput / macros / knob replays) MUST be ignored!
    assert knobpress.should_emit_key_pulse(0x0100, knobpress.LLKHF_INJECTED) is False
    assert knobpress.should_emit_key_pulse(0x0104, knobpress.LLKHF_INJECTED) is False
    assert knobpress.should_emit_key_pulse(0x0100, knobpress.LLKHF_LOWER_IL_INJECTED) is False
    assert knobpress.should_emit_key_pulse(0x0100, knobpress.LLKHF_INJECTED | 0x01) is False
    # Key-up events MUST be ignored!
    assert knobpress.should_emit_key_pulse(0x0101, 0) is False
    assert knobpress.should_emit_key_pulse(0x0105, 0) is False

    # Global callback setter is clean & clearable.
    marker = lambda: None
    prev = knobpress.get_key_pulse_callback()
    try:
        knobpress.set_key_pulse_callback(marker)
        assert knobpress.get_key_pulse_callback() is marker
        knobpress.set_key_pulse_callback(None)
        assert knobpress.get_key_pulse_callback() is None
    finally:
        knobpress.set_key_pulse_callback(prev)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows WH_KEYBOARD_LL hook smoke test")
def test_windows_key_pulse_hook_ignores_injected_keys_and_stops_cleanly() -> None:
    import ctypes

    pulses: list[int] = []
    hook = knobpress.KeyPulseHook(lambda: pulses.append(1))
    hook.start()
    try:
        # Inject F24 key-down + key-up via keybd_event (always sets LLKHF_INJECTED).
        user32 = ctypes.WinDLL("user32")
        user32.keybd_event(0x87, 0, 0, 0)
        user32.keybd_event(0x87, 0, 2, 0)
        time.sleep(0.15)
        assert pulses == []
        assert hook._thread is not None and hook._thread.is_alive()
    finally:
        hook.stop()
    hook.stop()  # idempotent
    assert knobpress._ACTIVE_PULSE_HOOKS == 0

    # KnobInputHook with explicit on_key_pulse also ignores injected F24 key-down.
    knob_pulses: list[int] = []
    kh = knobpress.KnobInputHook(lambda _k, _d: None, on_key_pulse=lambda: knob_pulses.append(1))
    kh.start()
    try:
        user32 = ctypes.WinDLL("user32")
        user32.keybd_event(0x87, 0, 0, 0)
        user32.keybd_event(0x87, 0, 2, 0)
        time.sleep(0.15)
        assert knob_pulses == []
    finally:
        kh.stop()


def test_provider_manager_integration_with_all_three_providers() -> None:
    hub = FeedHub()
    mgr = ProviderManager(hub)
    audio = AudioEndpointProvider(hub, interval=0.05, reader=lambda: {"muted": False, "volume": 55, "output": "DAC"})
    lyrics = LyricsProvider(hub, online_fetcher=lambda t, a: (f"[00:01.00]{t} lyric", None))
    typing = TypingProvider(hub, pulse_hook_factory=None)

    try:
        mgr.register(audio)
        mgr.register(lyrics)
        mgr.register(typing)

        assert mgr.privacy_sensitive_topics() == {"typing"}
        assert hub.get("typing")["state"] == "disabled"

        # Typing pulse ignored while disabled.
        mgr.on_key_pulse()
        assert hub.get("typing")["state"] == "disabled"

        # Activate audio + lyrics + typing demand.
        mgr.sync_demand({"audio", "lyrics", "typing"})
        assert _wait_until(lambda: hub.get("audio")["state"] == "ready")
        assert hub.get("audio")["value"] == {"muted": False, "volume": 55, "output": "DAC"}

        mgr.on_media_track({"has_media": True, "title": "Orbit", "artist": "Nova"})
        assert _wait_until(lambda: hub.get("lyrics")["state"] == "ready")
        assert hub.get("lyrics")["value"]["lines"] == [{"t": 1.0, "text": "Orbit lyric", "trans": ""}]

        # Enable typing via ProviderManager and deliver keyless pulse via on_key_pulse().
        mgr.update_config("typing", {"enabled": True})
        assert hub.get("typing")["state"] == "ready"
        mgr.on_key_pulse()
        assert hub.get("typing")["value"]["count"] == 1
        assert hub.get("typing")["value"]["wpm"] >= 1
    finally:
        mgr.close()
