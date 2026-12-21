"""WidgetRunner's keyboard status polling (no browser: only the data it feeds the widgets)."""
from __future__ import annotations

from conftest import Connect
from neos75screen.live.runner import WidgetRunner


def _raw(mode: int, battery: int, link: int) -> bytes:
    raw = bytearray(26)
    raw[13], raw[14], raw[16] = mode, battery, link
    return bytes(raw)


def _polls(fake) -> int:  # noqa: ANN001
    return sum(1 for r in fake.log if r[:2] == b"\xA5\x3B" and r[5] == 0x05)


def test_keyboard_status_is_polled_at_the_interval(connect: Connect) -> None:
    screen, fake, _ = connect(profile="v2-knob", keyboard_status=_raw(2, 64, 5))
    runner = WidgetRunner(["x.html"], screen=screen, log=lambda *_: None)
    assert runner._keyboard_status() == {"kb_battery": 64, "kb_charging": True, "kb_link": 5}
    fake.keyboard_status = _raw(0, 63, 4)
    assert runner._keyboard_status()["kb_battery"] == 64 and _polls(fake) == 1   # within the interval
    runner._keyboard_at -= runner.keyboard_interval
    assert runner._keyboard_status() == {"kb_battery": 63, "kb_charging": False, "kb_link": 4}


def test_unreported_and_unsupported(connect: Connect) -> None:
    screen, _, _ = connect(profile="v2-knob", keyboard_status=bytes(26))
    assert WidgetRunner(["x.html"], screen=screen)._keyboard_status()["kb_battery"] is None
    screen, fake, _ = connect(profile="v2-knob")
    assert WidgetRunner(["x.html"], screen=screen)._keyboard_status() == {} and _polls(fake) == 0


def test_paged_runner_follows_page_events(connect: Connect) -> None:
    from neos75screen.protocol import KnobEvent, PageEvent
    screen, _, _ = connect(profile="v2-knob", host_pages=True)
    runner = WidgetRunner(["a.html", "b.html", "c.html"], screen=screen)
    assert runner.paged
    runner._on_knob(KnobEvent(0))                 # a press does not switch in page mode
    assert runner._next_index() is None
    runner._on_page(PageEvent(2, 3))
    assert runner._wake.is_set() and runner._next_index() == 2
    runner.index = 2
    runner._force.clear()
    runner._on_page(PageEvent(1, 3))
    runner._on_page(PageEvent(2, 3))  # back before the render loop reads either event
    assert runner._next_index() is None and runner._force.is_set()


def test_unpaged_runner_switches_on_press(connect: Connect) -> None:
    from neos75screen.protocol import KnobEvent
    screen, _, _ = connect(profile="v2-knob")
    runner = WidgetRunner(["a.html", "b.html", "c.html"], screen=screen)
    assert not runner.paged
    runner._on_knob(KnobEvent(0)); runner._on_knob(KnobEvent(0))
    assert runner._next_index() == 2
    runner._on_knob(KnobEvent(1))                 # turns are the firmware's business
    assert runner._next_index() is None


def test_skip_stock_pages_queues_turns_and_ignores_presses(connect: Connect) -> None:
    from neos75screen.protocol import KnobEvent
    screen, fake, _ = connect(profile="v2-knob", host_pages=True, knob_takeover=True)
    screen.set_pages(5)
    runner = WidgetRunner(["a.html", "b.html", "c.html"], screen=screen, skip_stock_pages=True)
    runner._register()
    assert runner.skip_stock_pages and not runner.paged and fake.pages == 1
    runner._on_knob(KnobEvent(0))
    assert runner._next_index() is None
    for step in (-1, -1, -1, -1, -1):
        runner.step_page(step)
    assert runner._next_index() == 1
    runner.pages = runner.pages[:1]
    runner.step_page(1)
    assert runner._next_index() is None


def test_skip_stock_pages_falls_back_without_takeover(connect: Connect) -> None:
    screen, fake, _ = connect(profile="v2-knob", host_pages=True)
    runner = WidgetRunner(["a.html", "b.html"], screen=screen, skip_stock_pages=True)
    runner._register()
    assert not runner.skip_stock_pages and runner.paged and fake.pages == 2


def test_library_selection_roundtrip(tmp_path) -> None:  # noqa: ANN001
    import pytest
    from neos75screen.live import library
    config = tmp_path / "pages.json"
    defaults = library.load(config)
    assert defaults == ["neos_cassette", "neos_hifi_player", "neos_player", "neos_cover", "neos_hifi_meters"]
    assert [p.name for p in library.resolve(defaults)] == defaults
    assert not config.exists()  # Reading the defaults must not create a saved selection.
    library.save(config, ["neos_system", "neos_clock"])
    assert library.load(config) == ["neos_system", "neos_clock"]
    assert [p.stem for p in library.resolve(library.load(config))] == ["neos_system", "neos_clock"]
    assert library.page_label(0) == "Page 7" and library.page_label(7) == "Page 14"
    with pytest.raises(ValueError, match="unknown widget"):
        library.save(config, ["nope"])
    with pytest.raises(ValueError, match="at most 8"):
        library.resolve(["neos_clock"] * 9)
    assert library.load(config) == ["neos_system", "neos_clock"]   # a refused save leaves the file alone


def test_runner_follows_the_selection_file(connect: Connect, tmp_path) -> None:  # noqa: ANN001
    import os
    from neos75screen.live import library, runner as runner_module
    config = tmp_path / "pages.json"
    library.save(config, ["neos_clock", "neos_system"])
    screen, _, _ = connect(profile="v2-knob", host_pages=True)
    runner = WidgetRunner(screen=screen, config=config, log=lambda *_: None)
    assert [p.stem for p in runner.pages] == ["neos_clock", "neos_system"]
    runner._config_at -= runner_module.CONFIG_CHECK_S
    assert runner._config_changed() is None                        # unchanged file
    config.write_text('{"pages": ["neos_player"', encoding="utf-8")  # half-written: ignored
    os.utime(config, ns=(1, 1))
    runner._config_at -= runner_module.CONFIG_CHECK_S
    assert runner._config_changed() is None
    library.save(config, ["neos_player", "neos_clock", "neos_system"])
    runner._config_at -= runner_module.CONFIG_CHECK_S
    changed = runner._config_changed()
    assert [p.stem for p in changed] == ["neos_player", "neos_clock", "neos_system"]
    runner.pages = changed
    runner._register()
    assert screen.status().pages == 3


class _RegionScreen:
    """Records what WidgetRunner._show sends; `canvas` False answers regions with FRAME_NO_CANVAS."""

    def __init__(self, region: bool = True) -> None:
        from types import SimpleNamespace
        self.capabilities = SimpleNamespace(region=region, host_pages=False, telemetry=False)
        self.sent: list = []
        self.canvas = True

    def show_region(self, jpeg, x, y):  # noqa: ANN001, ANN201
        from types import SimpleNamespace
        from neos75screen import FrameRejected
        if not self.canvas:
            raise FrameRejected(6)
        self.sent.append(("region", x, y))
        return SimpleNamespace(hidden=False, shown=True, status=1)

    def show_jpeg(self, jpeg):  # noqa: ANN001, ANN201
        from types import SimpleNamespace
        self.sent.append(("full",))
        self.canvas = True
        return SimpleNamespace(hidden=False, shown=True)


def test_runner_sends_regions_full_frames_or_nothing() -> None:
    from PIL import Image, ImageDraw
    screen = _RegionScreen()
    runner = WidgetRunner(["x.html"], screen=screen, log=lambda *_: None)
    base = Image.new("RGB", (480, 360), (5, 5, 5))
    meter = base.copy(); ImageDraw.Draw(meter).rectangle((150, 150, 300, 160), fill="white")
    assert runner._show(base, None) and screen.sent == [("full",)]          # nothing shown yet
    assert runner._show(base, base) and screen.sent == [("full",)]          # unchanged: nothing sent
    assert runner._show(meter, base) and screen.sent[-1] == ("region", 144, 144)
    screen.canvas = False                                                    # e.g. slot was hidden
    assert runner._show(base, meter) and screen.sent[-1] == ("full",)
    old = _RegionScreen(region=False)
    runner = WidgetRunner(["x.html"], screen=old, log=lambda *_: None)
    assert runner._show(meter, base) and old.sent == [("full",)]            # older firmware: full frames


def test_live_mirror_tracks_only_confirmed_pixels_and_full_fallback() -> None:
    from PIL import Image
    from neos75screen.service.engine import ServiceRunner

    updates = []
    screen = _RegionScreen()
    runner = ServiceRunner(["custom.html"], screen=screen, on_update=updates.append)
    base = Image.new("RGB", (480, 360))
    assert runner._show(base, None) is base
    noisy = Image.new("RGB", base.size, (1, 0, 0))
    assert runner._show(noisy, base) is base
    assert updates == [base]
    noisy.putpixel((43, 33), (255, 0, 0))
    canvas = runner._show(noisy, base)
    assert screen.sent == [("full",), ("region", 32, 32)]
    assert updates[-1] is runner.last_frame is canvas
    assert canvas.getpixel((43, 33)) == (255, 0, 0)
    assert canvas.getpixel((200, 100)) == (0, 0, 0)
    screen.canvas = False
    moved = noisy.copy()
    moved.putpixel((43, 33), (0, 255, 0))
    assert runner._show(moved, canvas) is moved
    assert screen.sent[-1] == ("full",) and updates[-1] is moved
    assert len(runner.updates) == len(updates) == 3

    # Native media has exact transition cache keys, even with low contrast.
    screen.canvas = True
    moved.info["neos_media_key"] = (1, 0)
    following = Image.new("RGB", base.size, (2, 0, 0))
    following.info["neos_media_key"] = (1, 1)
    assert runner._show(following, moved) is following
    assert runner.frames == 3


def test_interactive_page_only_advances_and_receives_inputs_in_foreground() -> None:
    from neos75screen.protocol import PageEvent, VisibilityEvent

    runner = WidgetRunner(["arcade.html", "other.html"], screen=_RegionScreen())
    game, other = runner.pages
    runner._input_pages.add(game)
    first = {"active": True, "dt_ms": 0, "inputs": []}
    assert not runner.page_input("volume", "cw")
    assert runner._active_frame(game, 1) == first
    runner._wake_for_input = True
    assert runner.page_input("volume", "cw") and runner._wake.is_set()
    assert runner.page_input("screen", "press")
    assert runner._active_frame(game, 1.125) == {
        "active": True, "dt_ms": 125,
        "inputs": [{"knob": "volume", "gesture": "cw"}, {"knob": "screen", "gesture": "press"}],
    }
    assert runner._active_frame(game, 1.25)["inputs"] == []
    for _ in range(40):
        assert runner.page_input("volume", "cw")
    assert len(runner._active_frame(game, 1.5)["inputs"]) == 40
    assert runner.page_input("volume", "ccw")
    runner._on_visibility(VisibilityEvent(False, 0))
    assert not runner.page_input("volume", "cw")
    runner._on_visibility(VisibilityEvent(True, 0))
    assert runner._active_frame(game, 60) == first  # no elapsed time or queued input from before hiding
    runner._force.clear()
    assert runner.page_input("screen", "press")
    runner._on_page(PageEvent(1, 2))
    assert not runner.page_input("volume", "cw")
    runner.index = runner._next_index()
    assert runner._active_frame(other, 61) == first
    assert not runner.page_input("screen", "press")  # this page didn't opt in
    runner._on_page(PageEvent(0, 2))
    runner.index = runner._next_index()
    assert runner._active_frame(game, 100) == first


def test_page_cache_warmup_then_one_stale_page_at_a_time(monkeypatch) -> None:  # noqa: ANN001
    from types import SimpleNamespace
    from PIL import Image
    import io
    from neos75screen import FrameRejected
    from neos75screen.live import runner as runner_module

    now = [100.0]
    monkeypatch.setattr(runner_module.time, "monotonic", lambda: now[0])
    updates = []
    monkeypatch.setattr(runner_module.render, "update_widget", lambda tab, data: updates.append(data["frame"]))

    class Tab:
        def evaluate(self, *_): pass  # noqa: ANN001, ANN201
        def screenshot(self, type="png"):  # noqa: ANN001, ANN201, A002
            buf = io.BytesIO(); Image.new("RGB", (480, 360), (9, 9, 9)).save(buf, "PNG"); return buf.getvalue()

    class Cache:
        capabilities = SimpleNamespace(page_cache=True, host_pages=True, region=True, telemetry=False)
        cache_slot_bytes = 11360
        def __init__(self):
            self.ack_window = 1
            self.uploads: list[int] = []
            self.fail_pages: set[int] = set()
            self.result_shown = True
        def cache_page(self, page, jpeg):  # noqa: ANN001, ANN201
            assert len(jpeg) <= self.cache_slot_bytes
            self.uploads.append(page)
            if page in self.fail_pages:
                raise FrameRejected(2, decode_ms=10)
            return SimpleNamespace(hidden=not self.result_shown, shown=self.result_shown)

    screen = Cache()
    r = WidgetRunner(["a.html", "b.html", "c.html", "d.html"], screen=screen, log=lambda *_: None)
    r.index = 2
    tabs = {w: Tab() for w in r.pages}
    r._refresh_cache(tabs, {}, 1.0)
    assert sorted(screen.uploads) == [0, 1, 2, 3] and screen.uploads[0] == 2      # warm-up, shown page first
    assert updates == [{"active": False, "dt_ms": 0, "inputs": []}] * 4
    r._refresh_cache(tabs, {}, 1.0)
    assert len(screen.uploads) == 4                                               # all fresh, spacing
    r._cached[0] -= runner_module.CACHE_REFRESH_S; r._cached[1] -= runner_module.CACHE_REFRESH_S
    now[0] += runner_module.CACHE_SPACING_S
    r._refresh_cache(tabs, {}, 1.0)
    assert screen.uploads[4:] == [1]                                              # one, nearest stale page

    # Fast animated pages (period < 0.5, spacing == CACHE_REFRESH_S) must rotate through stale pages
    # instead of re-uploading only the currently visible page every cycle.
    r.index = 0
    for i in range(4):
        r._cached[i] = now[0]
    r._cache_at = now[0]
    seen: list[int] = []
    for _ in range(4):
        now[0] += runner_module.CACHE_REFRESH_S
        r._refresh_cache(tabs, {}, 0.08)
        seen.append(screen.uploads[-1])
    assert seen == [0, 1, 3, 2]

    # A persistently failing page stays in cooldown and must NOT starve healthy pages.
    screen.fail_pages = {0}
    failed_cycle: list[int] = []
    for _ in range(4):
        now[0] += runner_module.CACHE_REFRESH_S
        r._refresh_cache(tabs, {}, 0.08)
        failed_cycle.append(screen.uploads[-1])
    assert failed_cycle == [0, 1, 3, 2]
    assert 0 not in r._cache_jpeg and 1 in r._cache_jpeg

    # Unconfirmed cache result (e.g. timed-out status=None -> shown=False) preserves both
    # memoized JPEG encoding and cooldown timestamp while not counting unconfirmed bytes.
    screen.fail_pages.clear()
    screen.result_shown = False
    r._cache_jpeg[1] = (b"k", b"v")
    bytes_before = r.bytes
    r._upload_cache(1, b"v")
    assert r._cache_jpeg[1] == (b"k", b"v") and 1 in r._cached and r.bytes == bytes_before
    r._register  # re-registering (new pages) warms all again


def test_cache_refresh_waits_for_a_gap_in_live_animation(monkeypatch) -> None:  # noqa: ANN001
    from neos75screen.live import runner as runner_module

    now = 100.0
    monkeypatch.setattr(runner_module.time, "monotonic", lambda: now)
    screen = _RegionScreen()
    screen.capabilities.page_cache = screen.capabilities.host_pages = True
    screen.cache_slot_bytes = 18000
    runner = WidgetRunner(["a.html", "b.html"], screen=screen)
    tabs = {w: _Tab(audio=False) for w in runner.pages}
    uploads = []

    def refresh() -> None:
        runner._refresh_cache(tabs, {}, 1 / 12, upload=lambda page, jpeg: uploads.append(page))

    runner._changed_at = now
    refresh()
    assert uploads == [0, 1]  # initial cache fill
    now += runner_module.CACHE_REFRESH_S
    runner._changed_at = now
    refresh()
    assert uploads == [0, 1] and sum(t.shots for t in tabs.values()) == 2
    # An adaptive page limited to <2 fps is still animating, not an idle screen.
    runner._refresh_cache(tabs, {}, 0.7, upload=lambda page, jpeg: uploads.append(page), animating=True)
    assert uploads == [0, 1]
    now += runner_module.CACHE_QUIET_S
    refresh()
    assert uploads == [0, 1, 0]  # no extra cooldown after a deferral
    now += runner_module.CACHE_REFRESH_S
    runner._changed_at = now
    runner._cache_jpeg.pop(1)
    refresh()
    assert uploads == [0, 1, 0, 1]  # an invalidated slot still gets filled


def test_changed_previews_coalesce_and_retry_only_unconfirmed_slots(monkeypatch) -> None:  # noqa: ANN001
    from neos75screen.live import runner as R

    now = 100.0
    monkeypatch.setattr(R.time, "monotonic", lambda: now)
    screen = _RegionScreen()
    screen.capabilities.page_cache = screen.capabilities.host_pages = True
    screen.cache_slot_bytes = 18000
    runner = WidgetRunner(["custom.html", "other.html", "static.html"], screen=screen)
    tabs = {w: _Tab(False) for w in runner.pages}
    attempts = []

    def render(tab, data):
        if tab is not tabs[runner.pages[2]]:
            tab.color = (ord(data["title"] or "0"), 10, 10)

    def upload(page, jpeg):
        attempts.append(page)
        return len(attempts) != 1  # interrupted by a turn

    def tick(title, seconds):
        nonlocal now
        now += seconds
        runner._changed_at = now
        data = {"title": title, "has_media": bool(title), "artwork_id": "album" if title else "", "pos": now}
        runner._refresh_cache(tabs, data, .05, upload=upload, animating=True)

    monkeypatch.setattr(R.render, "update_widget", render)
    tick("A", 0)
    attempts.clear()
    tick("B", 1)  # same album cover
    tick("C", .05)
    tick("C", .05)
    assert not attempts
    tick("C", .2)
    assert attempts == [1]  # adjacent page first
    for _ in range(12):
        tick("C", .25)
    assert attempts == [1, 0, 1]  # unchanged static page needs no upload
    runner._hidden = True
    tick("", 1)
    tick("", 2)
    assert attempts == [1, 0, 1]
    runner._hidden = False
    tick("", 0)
    tick("", .5)
    assert attempts == [1, 0, 1, 1, 0]


def test_repeated_cache_timeouts_back_off_until_the_track_changes(monkeypatch) -> None:  # noqa: ANN001
    from neos75screen.live import runner as R

    now = 100.0
    monkeypatch.setattr(R.time, "monotonic", lambda: now)
    monkeypatch.setattr(R.render, "update_widget", lambda *_: None)
    screen = _RegionScreen()
    screen.capabilities.page_cache = screen.capabilities.host_pages = True
    screen.cache_slot_bytes = 18000
    runner = WidgetRunner(["page.html"], screen=screen)
    tabs = {runner.pages[0]: _Tab(False)}
    attempts = []

    def timeout(page, jpeg):
        attempts.append(now)
        return False

    for _ in range(40):
        runner._changed_at = now
        runner._refresh_cache(tabs, {"title": "A"}, .1, timeout)
        now += .1
    assert len(attempts) == 2
    for _ in range(5):
        runner._refresh_cache(tabs, {"title": "B"}, .1, timeout)
        now += .1
    assert len(attempts) == 3


def test_cache_sender_skips_superseded_art_and_services_a_busy_link(monkeypatch) -> None:  # noqa: ANN001
    from PIL import Image
    from neos75screen.live import runner as R

    runner = WidgetRunner(["a.html", "b.html"], screen=_RegionScreen())
    sender = R._Sender(runner)
    frame = Image.new("RGB", (480, 360))
    sent = []
    now = 0.0
    monkeypatch.setattr(R.time, "perf_counter", lambda: now)

    def show(image, previous):
        sent.append("first" if previous is None else "live")
        if previous is None:
            sender.post(frame, False)  # another frame waiting before the previous one finishes
        return image

    def upload(page, jpeg):
        sent.append(jpeg)
        return True

    monkeypatch.setattr(runner, "_show", show)
    monkeypatch.setattr(runner, "_upload_cache", upload)
    runner._cache_writes[0] = sender.cache(0, b"old")
    runner._changed_previews({"title": "A"}, {}, now)
    runner._warm = False
    runner._changed_previews({"title": "B"}, {}, now)
    write = sender.cache(1, b"new", urgent=True)
    sender.shown = frame
    sender.post(frame, True)
    now += R.CACHE_UPDATE_S
    sender.start()
    try:
        _wait_until(lambda: len(sent) >= 3)
    finally:
        sender.stop()
    assert sent == ["first", b"new", "live"] and write.confirmed


def test_departure_caches_last_confirmed_regions_after_the_new_full_frame() -> None:
    import io
    import time
    from types import SimpleNamespace

    from PIL import Image
    from neos75screen.live import runner as R
    from neos75screen.protocol import PageEvent

    class Screen(_RegionScreen):
        page = 0
        cache_slot_bytes = 18176
        acknowledge = True

        def show_region(self, jpeg, x, y):
            result = super().show_region(jpeg, x, y)
            result.shown = self.acknowledge
            return result

        def cache_page(self, page, jpeg):
            self.sent.append(("cache", page, jpeg))
            return SimpleNamespace(shown=True)

    screen = Screen()
    screen.capabilities.host_pages = screen.capabilities.page_cache = True
    runner = WidgetRunner(["game.html", "cover.html"], screen=screen)
    data = {"title": "A", "artwork_id": "a"}
    runner._changed_previews(data, {}, time.monotonic())
    runner._warm = False
    sender = runner._sender = R._Sender(runner)
    sender.start()
    try:
        red = Image.new("RGB", (480, 360), "red")
        visit = runner._frame_visit(True, data)
        sender.post(red, True, 0, visit=visit)
        _wait_until(lambda: visit.shown is red)
        moved = red.copy()
        moved.paste("blue", (128, 128, 192, 192))
        sender.post(moved, False, 0, visit=runner._frame_visit(False, data))
        _wait_until(lambda: visit.shown is not red)
        assert screen.sent[-1][0] == "region"

        # Neither the rejected update nor an even newer capture ever reached the screen.
        screen.acknowledge = False
        sender.post(red, False, 0, visit=visit)
        _wait_until(lambda: sender.shown is None)
        runner._last_frame = Image.new("RGB", red.size, "white")
        screen.page = 1
        runner._on_page(PageEvent(1, 2))
        runner.index = runner._next_index()
        assert runner._cache_blocked
        runner._force.clear()
        runner._cache_at = time.monotonic()  # no cooldown for a page we just left
        sender.post(Image.new("RGB", red.size, "green"), True, 1, visit=runner._frame_visit(True, data))
        runner._refresh_cache({}, data, .05, animating=True)
        _wait_until(lambda: runner._cache_writes[0].confirmed)
        assert screen.sent[-2] == ("full",) and screen.sent[-1][:2] == ("cache", 0)
        jpeg = screen.sent[-1][2]
        assert len(jpeg) <= screen.cache_slot_bytes
        with Image.open(io.BytesIO(jpeg)) as preview:
            assert preview.getpixel((20, 20))[0] > 245
            assert preview.getpixel((160, 160))[2] > 245
            assert preview.getpixel((160, 160))[0] < 10
        # Idle maintenance can restore a slot lost to a stock page without rendering the game.
        runner._cached[0] -= 60
        runner._cached[1] = time.monotonic()
        runner._cache_at -= 60
        runner._refresh_cache({}, data, 1)
        _wait_until(lambda: screen.sent[-2][0] == "cache")
        assert screen.sent[-1] == ("cache", 0, jpeg)
    finally:
        sender.stop()


def test_departure_waits_on_stock_retries_and_expires_on_new_art_or_edits(monkeypatch) -> None:
    from PIL import Image
    from neos75screen.live import runner as R
    from neos75screen.protocol import PageEvent, VisibilityEvent

    now = 100.0
    monkeypatch.setattr(R.time, "monotonic", lambda: now)
    screen = _RegionScreen()
    screen.capabilities.host_pages = screen.capabilities.page_cache = True
    screen.cache_slot_bytes = 18176
    runner = WidgetRunner(["a.html", "b.html"], screen=screen)
    data = {"title": "A", "artwork_id": "a"}
    runner._changed_previews(data, {}, now)
    runner._warm = False
    uploads = []

    def upload(i, jpeg):
        uploads.append((i, jpeg))
        return len(uploads) > 1

    frame = Image.new("RGB", (480, 360), "blue")
    runner._frame_visit(True, data).shown = frame
    runner._on_visibility(VisibilityEvent(False, 0))
    assert runner._next_index() is None
    runner._refresh_cache({}, data, 1, upload)
    assert not uploads
    runner._on_visibility(VisibilityEvent(True, 0))
    runner._force.clear()
    runner._refresh_cache({}, data, .05, upload)
    runner._refresh_cache({}, data, .05, upload)
    now += R.CACHE_SPACING_S
    runner._refresh_cache({}, data, .05, upload)
    assert len(uploads) == 2 and uploads[0] == uploads[1] and uploads[0][0] == 0

    # B was passed over before its first frame completed. A late completion cannot populate B or A.
    runner._on_page(PageEvent(1, 2))
    runner.index = runner._next_index()
    late = runner._frame_visit(True, data)
    runner._on_page(PageEvent(0, 2))
    runner.index = runner._next_index()
    late.shown = frame
    assert runner._exit_frames == {0: uploads[0][1]}
    runner._frame_visit(True, data).shown = frame
    runner._on_visibility(VisibilityEvent(False, 0))
    runner._next_index()
    data["artwork_id"] = "new"
    runner._refresh_cache({}, data, 1, upload)
    assert not runner._exit_frames and len(uploads) == 2
    runner._frame_visit(True, data).shown = frame
    runner._reset_preview(0)
    runner._save_departure()
    assert not runner._exit_frames


def test_sender_cache_error_preserves_shown_canvas(monkeypatch) -> None:  # noqa: ANN001
    import threading
    from PIL import Image
    from neos75screen import FrameRejected
    from neos75screen.live import runner as runner_module
    from neos75screen.live.runner import _Sender

    monkeypatch.setattr(runner_module.time, "sleep", lambda _s: None)
    shown: list[tuple[int, bool]] = []
    cache_failed = threading.Event()
    logs: list[str] = []

    class Runner:
        log = staticmethod(logs.append)
        _still_on = staticmethod(lambda page: True)
        _cache_blocked = False
        _cached = {1: 123.0, 2: 123.0}
        _cache_jpeg = {1: (b"k1", b"x"), 2: (b"k2", b"new")}
        _cache_gen = {1: 1, 2: 2}
        def _show(self, frame, previous):  # noqa: ANN001, ANN201
            shown.append((frame.getpixel((0, 0))[0], previous is None))
            return frame
        def _upload_cache(self, page, jpeg):  # noqa: ANN001, ANN201
            cache_failed.set()
            if page == 1:
                raise FrameRejected(2, decode_ms=10)
            raise ValueError("bad jpeg")

    sender = _Sender(Runner()); sender.start()
    f1 = Image.new("RGB", (4, 4), (10, 10, 10))
    f2 = Image.new("RGB", (4, 4), (20, 20, 20))
    sender.post(f1, True)
    _wait_until(lambda: len(shown) == 1)
    sender.cache(1, b"x", gen=1)
    assert cache_failed.wait(2)
    _wait_until(lambda: len(logs) == 1)
    # Cooldown in _cached is preserved so failing page 1 cannot starve others; stale JPEG is dropped.
    assert Runner._cached[1] == 123.0 and 1 not in Runner._cache_jpeg and sender.shown is f1
    assert "decode 10 ms" in logs[0]

    # A stale-generation ValueError also keeps _Sender alive, keeps shown intact, and does NOT
    # clobber a newer generation's _cache_jpeg entry.
    cache_failed.clear()
    sender.cache(2, b"old", gen=1)
    assert cache_failed.wait(2)
    _wait_until(lambda: len(logs) == 2)
    assert Runner._cache_jpeg[2] == (b"k2", b"new") and sender.shown is f1
    assert "bad jpeg" in logs[1]

    sender.post(f2, False)
    _wait_until(lambda: len(shown) == 2)
    assert shown[-1] == (20, False)  # canvas stayed intact: incremental update, no black-flash full redraw
    sender.stop()


def test_sender_reregister_interleaving_drops_stale_uc_and_preserves_new_epoch() -> None:
    import threading
    from types import SimpleNamespace
    from neos75screen import FrameRejected
    from neos75screen.live.runner import _Sender

    in_flight = threading.Event()
    release_old = threading.Event()
    uploads: list[tuple[int, bytes]] = []
    set_pages_calls: list[int] = []

    class FakeCacheScreen:
        capabilities = SimpleNamespace(page_cache=True, host_pages=True, region=True, telemetry=False, max_frame_bytes=172804)
        cache_slot_bytes = 20000
        ack_window = 2
        def set_pages(self, count: int) -> int:
            set_pages_calls.append(count)
            return 0
        def cache_page(self, page: int, jpeg: bytes):  # noqa: ANN201
            uploads.append((page, jpeg))
            if jpeg == b"old0":
                in_flight.set()
                release_old.wait(2)
                raise FrameRejected(2)
            return SimpleNamespace(hidden=False, shown=True)

    r = WidgetRunner(["a.html", "b.html"], screen=FakeCacheScreen(), log=lambda *_: None)
    sender = _Sender(r)
    r._sender = sender
    sender.start()
    try:
        r._cache_jpeg[0] = (b"k0", b"old0")
        r._cache_gen[0] = 1
        old_epoch = r._cache_epoch
        # Enqueue page 0 (starts immediately and blocks inside cache_page) + page 1 (stays queued).
        sender.cache(0, b"old0", gen=1, epoch=old_epoch)
        assert in_flight.wait(2)
        sender.cache(1, b"old1", gen=1, epoch=old_epoch)

        # Trigger _register() on another thread: it blocks on _cache_op_lock until old0 completes,
        # then increments _cache_epoch, flushes old1 from sender.jobs, and calls set_pages().
        reg_done = threading.Event()
        def _do_reg() -> None:
            r._register()
            reg_done.set()
        t = threading.Thread(target=_do_reg, daemon=True)
        t.start()
        _wait_until(lambda: r._cache_epoch == old_epoch + 1)
        release_old.set()
        assert reg_done.wait(2)
        t.join(2)

        assert r._cache_epoch == old_epoch + 1 and set_pages_calls == [2]
        # Stale queued old1 must never be uploaded after re-registration.
        assert all(jpg != b"old1" for _, jpg in uploads)
        # New epoch upload succeeds cleanly and leaves _cache_jpeg intact.
        r._cache_jpeg[0] = (b"k_new", b"new0")
        r._cache_gen[0] = 1
        sender.cache(0, b"new0", gen=1, epoch=r._cache_epoch)
        _wait_until(lambda: (0, b"new0") in uploads)
        assert r._cache_jpeg[0] == (b"k_new", b"new0")
    finally:
        sender.stop()


def test_full_frame_respects_max_frame_bytes_and_sender_survives_value_error(connect: Connect, monkeypatch) -> None:  # noqa: ANN001
    import random
    from PIL import Image
    from neos75screen.live import runner as runner_module
    from neos75screen.live.runner import _Sender

    monkeypatch.setattr(runner_module.time, "sleep", lambda _s: None)
    screen, fake, _ = connect()
    r = WidgetRunner(["x.html"], screen=screen, quality=95, log=lambda *_: None)
    sender = _Sender(r)
    sender.start()
    try:
        # High-detail 480x360 noise at quality=95 would exceed 172804 B without max_bytes budgeting.
        rng = random.Random(7)
        noisy = Image.frombytes("RGB", (480, 360), rng.randbytes(480 * 360 * 3))
        sender.post(noisy, True)
        _wait_until(lambda: len(fake.shown) == 1)
        assert sender.is_alive() and sender.failures == 0

        # Foreground ValueError (e.g. odd image dimensions) must be caught without killing _Sender.
        sender.post(Image.new("RGB", (17, 17), (5, 5, 5)), True)
        _wait_until(lambda: sender.failures == 1)
        assert sender.is_alive() and sender.shown is None
        sender.post(Image.new("RGB", (480, 360), (40, 40, 40)), False)
        _wait_until(lambda: len(fake.shown) == 2 and sender.failures == 0)
        assert sender.is_alive() and sender.failures == 0
    finally:
        sender.stop()


def test_full_frame_counter_waits_for_display_confirmation() -> None:
    from types import SimpleNamespace
    from PIL import Image

    class Screen(_RegionScreen):
        def show_jpeg(self, jpeg):  # noqa: ANN001, ANN201
            assert runner.frames == runner.bytes == 0
            self.sent.append(jpeg)
            return SimpleNamespace(shown=len(self.sent) == 2)

    screen = Screen()
    runner = WidgetRunner(["x.html"], screen=screen)
    frame = Image.new("RGB", (480, 360))
    assert not runner._show(frame, None)
    assert runner._show(frame, None)
    assert runner.frames == 1 and runner.bytes == len(screen.sent[-1])


def test_region_unconfirmed_timeout_invalidates_both_ur_paths() -> None:
    from types import SimpleNamespace
    from PIL import Image, ImageDraw

    class TimeoutRegionScreen(_RegionScreen):
        def __init__(self) -> None:
            super().__init__(region=True)
            self.region_shown = True
        def show_region(self, jpeg, x, y):  # noqa: ANN001, ANN201
            self.sent.append(("region", x, y))
            return SimpleNamespace(hidden=False, shown=self.region_shown, status=1 if self.region_shown else None)

    screen = TimeoutRegionScreen()
    r = WidgetRunner(["x.html"], screen=screen, log=lambda *_: None)
    base = Image.new("RGB", (480, 360), (5, 5, 5))
    meter = base.copy(); ImageDraw.Draw(meter).rectangle((150, 150, 300, 160), fill="white")
    base.info["neos_media_key"] = ("k", 0)
    meter.info["neos_media_key"] = ("k", 1)

    assert r._show(base, None) is base
    # A timeout on either a fresh or cached region invalidates the comparison canvas.
    screen.region_shown = False
    assert r._show(meter, base) is None

    # Populate the media cache on a confirmed pass, then retry from cache.
    screen.region_shown = True
    assert r._show(meter, base) is meter
    screen.region_shown = False
    assert r._show(meter, base) is None



def _wait_until(predicate, timeout: float = 2.0) -> None:  # noqa: ANN001
    import time
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(0.005)
    assert predicate()


def test_sender_sends_the_newest_frame_and_survives_errors(monkeypatch) -> None:  # noqa: ANN001
    import threading
    from PIL import Image
    from neos75screen import FrameRejected
    from neos75screen.live import runner as runner_module
    from neos75screen.live.runner import _Sender

    monkeypatch.setattr(runner_module.time, "sleep", lambda _s: None)
    shown = []
    entered = threading.Event()
    gate = threading.Event()
    rejected = threading.Event()

    class Runner:
        log = staticmethod(lambda *_: None)
        _still_on = staticmethod(lambda page: True)
        _cache_blocked = False
        def _show(self, frame, previous):  # noqa: ANN001, ANN201
            entered.set()
            gate.wait(2)
            if frame.getpixel((0, 0)) == (1, 1, 1):
                rejected.set()
                raise FrameRejected(3)
            shown.append((frame.getpixel((0, 0))[0], previous is None))
            return frame
        def _upload_cache(self, page, jpeg):  # noqa: ANN001, ANN201
            shown.append(("cache", page))

    sender = _Sender(Runner()); sender.start()
    frames = [Image.new("RGB", (4, 4), (v, v, v)) for v in (10, 20, 30)]
    sender.post(frames[0], True)
    assert entered.wait(2)                # the sender is now busy with frame 10 (gate closed)
    sender.post(frames[1], False); sender.post(frames[2], False)   # 20 is replaced by 30
    sender.cache(3, b"x")
    gate.set()
    _wait_until(lambda: len(shown) == 3)
    assert shown == [(10, True), (30, False), ("cache", 3)]
    sender.post(Image.new("RGB", (4, 4), (1, 1, 1)), False)        # rejected: logged, goes on
    assert rejected.wait(2)
    _wait_until(lambda: sender.failures == 1)
    sender.post(frames[0], False)
    _wait_until(lambda: len(shown) == 4)
    assert shown[-1] == (10, True)        # after a failure the next frame is sent in full
    sender.stop()


def test_sender_drops_frames_of_a_page_the_knob_left() -> None:
    from PIL import Image
    from neos75screen.live.runner import _Sender

    sent = []

    class Runner:
        log = staticmethod(lambda *_: None)
        late_frames = 0
        page = 1
        _sending_page = None
        def _still_on(self, page):  # noqa: ANN001, ANN201
            return page is None or page == self.page
        def _show(self, frame, previous):  # noqa: ANN001, ANN201
            sent.append(frame.getpixel((0, 0))[0])
            return frame

    r = Runner(); sender = _Sender(r); sender.start()
    sender.post(Image.new("RGB", (4, 4), (10, 10, 10)), True, 1)
    _wait_until(lambda: sent == [10])
    r.page = 2                                                      # the knob moved to page 2
    sender.post(Image.new("RGB", (4, 4), (20, 20, 20)), False, 1)   # rendered before: dropped
    _wait_until(lambda: sender.frame is None and sender.shown is None)
    sender.post(Image.new("RGB", (4, 4), (30, 30, 30)), True, 2)
    _wait_until(lambda: sent == [10, 30] and sender.shown is not None)
    sender.stop()
    assert sent == [10, 30] and sender.shown is not None


def test_adaptive_fps_probes_the_slower_stage_and_keeps_headroom() -> None:
    from neos75screen.live.pacing import AdaptiveFPS

    for render_s, send_s in [(0.020, 0.044), (0.044, 0.020)]:
        rate = AdaptiveFPS(12, 30)
        for _ in range(6):
            for i in range(12):
                rate.observe(render_s, 0.100 if i in (0, 9) else send_s, False)
        assert rate.fps == 19  # floor(0.85 / 0.044), including two isolated clock ticks
        for _ in range(12):
            rate.observe(0.025, 0.049, False)
        assert rate.fps == 19  # still sustainable, no shuffling near the threshold
        for _ in range(12):
            rate.observe(0.025, 0.070, False)
        assert rate.fps == 15
        for _ in range(120):
            rate.observe(0.010, 0.010, False)
        assert rate.fps == 30
        rate.observe(0.020, 0.020, True)
        assert rate.fps == 30
        rate.observe(0.020, 0.020, True)
        assert rate.fps == 24
        for _ in range(120):
            rate.observe(0.010, 0.300, False)
        assert rate.fps == 3


def test_pipelined_fps_keeps_sender_fed_but_obeys_ceiling_and_errors() -> None:
    from neos75screen.live.pacing import AdaptiveFPS

    rate = AdaptiveFPS(30, 36, pipelined=True)
    for _ in range(36):
        rate.observe(0.018, 0.032, False)
    assert rate.fps == 36
    for i in range(12):
        rate.observe(0.018 if i < 8 else 0.055, 0.032, False)
    assert rate.fps == 36
    for _ in range(12):
        rate.observe(0.085, 0.032, False)
    assert 0 < rate.fps < 36
    before = rate.fps
    rate.observe(0.014, 0.026, True)
    rate.observe(0.014, 0.026, True)
    assert rate.fps < before


def test_windows_frame_wait_yields_to_input_and_leaves_idle_poll_interruptible(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from neos75screen.live import pacing

    wake, timer = Mock(), Mock()
    monkeypatch.setattr(pacing, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(pacing, "time", timer)
    timer.perf_counter.side_effect = [0.0, 0.015, 0.1, 0.103]
    wake.is_set.side_effect = [False, True, False]
    pacing.wait_for_frame(wake, 0.030)
    timer.sleep.assert_called_once_with(0.015)
    pacing.wait_for_frame(wake, 0.002)
    timer.sleep.assert_called_with(0.002)
    pacing.wait_for_frame(wake, 0.250)
    wake.wait.assert_called_once_with(0.250)


def test_adaptive_fps_recovers_fractional_rates_without_hunting() -> None:
    from neos75screen.live.pacing import AdaptiveFPS

    rate = AdaptiveFPS(1, 30)
    for cost, expected in [(0.500, 1.7), (0.300, 2.8), (0.283, 3.0), (0.284, 3.0), (0.300, 3.0)]:
        for _ in range(12):
            rate.observe(0.020, cost, False)
        assert rate.fps == expected

    rate = AdaptiveFPS(2, 30)
    rate.back_off()
    assert rate.fps == 1.6  # a 20% reduction, not a drop straight to the 1 fps floor


def test_adaptive_sender_counts_whole_updates_and_ignores_cache_stalls(monkeypatch) -> None:
    from types import SimpleNamespace
    from PIL import Image
    from neos75screen.live import runner as R

    screen = _RegionScreen()
    runner = WidgetRunner(["tape.html"], screen=screen, log=lambda *_: None)
    sender = R._Sender(runner)
    rate = R.AdaptiveFPS(12, 30)
    now = 0.0
    monkeypatch.setattr(R, "time", SimpleNamespace(perf_counter=lambda: now))
    samples = []
    monkeypatch.setattr(rate, "observe", lambda *args: samples.append(args))

    def send_region(*args):  # noqa: ANN002, ANN202
        nonlocal now
        now += 0.025
        return SimpleNamespace(shown=True)

    monkeypatch.setattr(screen, "show_region", send_region)
    blank = Image.new("RGB", (480, 360))
    moved = blank.copy()
    for x in (144, 336):
        moved.putpixel((x, 160), (255, 255, 255))

    def upload(*args) -> None:  # noqa: ANN002
        nonlocal now
        now += 0.300
        sender.post(blank, False, pacing=rate)
        sender.post(moved, False, pacing=rate, render_s=0.020)

    monkeypatch.setattr(runner, "_upload_cache", upload)
    sender.start()
    try:
        sender.post(blank, True, pacing=rate)
        _wait_until(lambda: sender.shown is blank)
        sender.cache(1, b"cache")
        _wait_until(lambda: sender.shown is moved)
        assert runner.regions == 2 and len(samples) == 1
        render_s, send_s, replaced = samples[0]
        assert render_s == 0.020 and abs(send_s - 0.050) < 1e-6 and not replaced
        monkeypatch.setattr(screen, "show_region", lambda *_: SimpleNamespace(shown=False))
        sender.post(blank, False, pacing=rate)
        _wait_until(lambda: sender.shown is None)
        assert rate.fps < 12 and len(samples) == 1
    finally:
        sender.stop()


class _Tab:
    """A browser tab with a picture that only changes when told to; counts renders."""

    def __init__(self, audio: bool, fps: float = 12, max_fps: float = 0) -> None:
        import io
        from PIL import Image
        self.audio, self.fps, self.shots, self.color = audio, fps, 0, (10, 10, 10)
        self.max_fps = max_fps
        self._io, self._image = io, Image

    def evaluate(self, function: str, arg: object = None) -> object:
        if "dataset.fps" in function:
            return self.fps
        if "dataset.maxFps" in function:
            return self.max_fps
        if "'audio' in" in function:
            return self.audio
        return 0

    def screenshot(self) -> bytes:
        self.shots += 1
        buf = self._io.BytesIO()
        self._image.new("RGB", (480, 360), self.color).save(buf, "PNG")
        return buf.getvalue()

    def close(self) -> None:
        pass


def test_live_pages_adapt_by_default_and_respect_author_limits(tmp_path) -> None:
    from neos75screen.live.pacing import DEFAULT_FPS, MAX_FPS, AdaptiveFPS, page_rates

    for invalid in (0, 1e-12, float("inf"), float("nan")):
        assert page_rates(invalid, invalid) == (DEFAULT_FPS, MAX_FPS)
    rate = AdaptiveFPS(DEFAULT_FPS, MAX_FPS)
    for _ in range(400):
        rate.observe(0.010, 0.008, False)
    assert rate.fps == MAX_FPS > 30
    for runner in [WidgetRunner(["a.html"], screen=_RegionScreen()),
                   WidgetRunner(["a.html"], screen=_RegionScreen(region=False)),
                   WidgetRunner(["a.html"], out_dir=tmp_path)]:
        widget = runner.pages[0]
        for fps, maximum, expected in [(12, 24, 24), (12, 60, 60), (12, 12, None), (0, 0, MAX_FPS)]:
            runner._read_page_attrs(_Tab(False, fps, maximum), widget)
            assert runner._fps.get(widget, DEFAULT_FPS) == 12
            assert runner._max_fps.get(widget) == (expected if runner.screen else None)


def test_idle_sampling_detects_restarted_loops_without_drifting_on_clocks() -> None:
    from neos75screen.live.pacing import IdlePoll
    from neos75screen.live.runner import MOTION_GAP_S

    for fps in (1, 4, 6, 8):
        idle = IdlePoll()
        now, previous = 0.0, 0
        changes = []
        while now < 15:
            # A clock ticking every second, or a 1 s loop that starts after a static intro.
            picture = int(now) if fps == 1 else int(max(0, now - 3) * fps) % fps
            changed = picture != previous
            if changed:
                changes.append(now)
            previous = picture
            now += idle.delay(now, 1.0, 1 / 12, changed)
        if fps == 1:
            assert changes == list(range(1, 15))
        else:
            assert any(b - a < MOTION_GAP_S and b < 6 for a, b in zip(changes, changes[1:]))


def _run_with_stubs(monkeypatch, runner, tabs, seconds, *, idle_after: float = 0.3,  # noqa: ANN001, ANN202
                    idle_fps: float | None = None):
    """Run the render loop for `seconds` with stub tabs and data sources; returns the spectrum starts."""
    import threading
    from contextlib import nullcontext

    from neos75screen.live import runner as R

    class Stub:
        starts = 0

        def __init__(self) -> None:
            type(self).starts += 1

        def start(self):  # noqa: ANN202
            return self

        def stop(self) -> None:
            pass

        def snapshot(self) -> dict:
            return {}

    class Spectrum(Stub):
        starts = 0

    class Browser:
        def new_page(self) -> _Tab:
            return tabs.pop(0)

        def close(self) -> None:
            pass

    monkeypatch.setattr(R, "SystemProvider", Stub)
    monkeypatch.setattr(R, "MediaProvider", Stub)
    monkeypatch.setattr(R, "SpectrumProvider", Spectrum)
    monkeypatch.setattr(R.cdp, "launch", lambda args: Browser())
    monkeypatch.setattr(R.contextlib, "closing", lambda b: nullcontext(b))
    monkeypatch.setattr(R.WidgetRunner, "_open", lambda self, page, widget: None)
    monkeypatch.setattr(R, "IDLE_AFTER_S", idle_after)
    if idle_fps is not None:
        monkeypatch.setattr(R, "IDLE_FPS", idle_fps)
    t = threading.Thread(target=runner.run, kwargs={"seconds": seconds}, daemon=True)
    t.start()
    wake = threading.Timer(seconds + 0.02, runner._wake.set)
    wake.daemon = True
    wake.start()
    try:
        t.join(seconds + 5)
    finally:
        wake.cancel()
    return Spectrum.starts


def test_unchanged_page_is_rendered_less_often(connect: Connect, monkeypatch) -> None:  # noqa: ANN001
    screen, _, _ = connect(profile="v2-knob")
    runner = WidgetRunner(["a.html"], screen=screen, log=lambda *_: None)
    tab = _Tab(audio=False, fps=40)
    _run_with_stubs(monkeypatch, runner, [tab], 0.45, idle_after=0.08, idle_fps=10.0)
    # 40 fps for the first 0.08 s (~3 shots), then 10 fps (~4 shots): far fewer than 0.45 s x 40 = 18
    assert 4 <= tab.shots <= 11


def test_hidden_slot_is_not_rendered_and_audio_only_when_asked(connect: Connect, monkeypatch) -> None:  # noqa: ANN001
    from neos75screen.protocol import VisibilityEvent
    screen, _, _ = connect(profile="v2-knob")
    runner = WidgetRunner(["a.html"], screen=screen, log=lambda *_: None)
    runner._on_visibility(VisibilityEvent(False, 0))
    tab = _Tab(audio=True)
    assert _run_with_stubs(monkeypatch, runner, [tab], 0.15) == 0 and tab.shots == 0
    runner = WidgetRunner(["a.html"], screen=screen, log=lambda *_: None)
    tab = _Tab(audio=True)
    assert _run_with_stubs(monkeypatch, runner, [tab], 0.15) == 1 and tab.shots > 0
    runner = WidgetRunner(["a.html"], screen=screen, log=lambda *_: None)
    tab = _Tab(audio=False)
    assert _run_with_stubs(monkeypatch, runner, [tab], 0.15) == 0 and tab.shots > 0
