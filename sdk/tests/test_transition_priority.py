"""Content-independent scheduling in the live renderer. No browser, device, or wall-clock sleeps."""
from types import SimpleNamespace

import pytest
from PIL import Image

from neos75screen.live import runner as live


class Clock:
    now = 100.0

    def monotonic(self) -> float:
        return self.now

    time = perf_counter = monotonic

    def wait(self, delay: float) -> None:
        assert delay > 0
        self.now += delay


@pytest.fixture
def clock(monkeypatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(live, "time", clock)
    return clock


def make_runner(*, paged: bool = True) -> live.WidgetRunner:
    caps = SimpleNamespace(host_pages=paged, page_cache=paged, telemetry=False)
    screen = SimpleNamespace(capabilities=caps, cache_slot_bytes=18000, page=0,
                             lost=None, on_knob=lambda cb: None, on_visibility=lambda cb: None)
    return live.WidgetRunner(["a.html", "b.html"], screen=screen)


@pytest.mark.parametrize("pattern", ["still", "tick", "animation", "slow"])
def test_unmarked_page_after_idle(clock, monkeypatch, pattern):
    runner = make_runner(paged=False)
    runner.screen.dual_hid_active = True
    widget = runner.pages[0]
    transition = clock.now + live.IDLE_AFTER_S + 1
    samples, modes = [], []

    class Stub:
        def start(self):
            return self

        def stop(self):
            pass

        def snapshot(self):
            return {}

    class Media(Stub):
        def snapshot(self):
            # Changes in media metadata alone must not trigger a burst.
            if pattern == "still":
                return {"has_media": True, "title": "B" if clock.now >= transition else "A"}
            return {}

    class Tab:
        def evaluate(self, script):
            assert "classList" not in script
            return 0

    def sync(browser, tabs, *args):
        tabs[widget] = Tab()
        runner._read_page_attrs(tabs[widget], widget)

    def capture(tab):
        level = 0
        if clock.now >= transition and pattern != "still":
            level = 1 if pattern == "tick" else len(samples) + 1
            if pattern == "slow":
                level = 1 + int((clock.now - transition) * 4)
        return bytes([level]), Image.new("RGB", (480, 360), (level, 30, 40))

    def record(tabs, data, period, **kwargs):
        samples.append((clock.now, period, runner._sender.cache_after))
        if clock.now >= transition + .5:
            runner.screen.dual_hid_active = False

    def post(sender, frame, *args, pacing=None, **kwargs):
        sender.shown = frame
        if pacing is not None:
            modes.append(pacing.pipelined)

    monkeypatch.setattr(live, "MediaProvider", Media)
    monkeypatch.setattr(live, "SystemProvider", Stub)
    monkeypatch.setattr(live, "_capture", capture)
    monkeypatch.setattr(runner, "_sync_tabs", sync)
    monkeypatch.setattr(runner, "_update_tab", lambda *a, **kw: None)
    monkeypatch.setattr(runner, "_refresh_cache", record)
    monkeypatch.setattr(runner._wake, "wait", clock.wait)
    monkeypatch.setattr(live, "wait_for_frame", lambda wake, delay: clock.wait(delay))
    monkeypatch.setattr(live._Sender, "start", lambda self: None)
    monkeypatch.setattr(live._Sender, "is_alive", lambda self: True)
    monkeypatch.setattr(live._Sender, "stop", lambda self: None)
    monkeypatch.setattr(live._Sender, "post", post)
    runner.run(seconds=live.IDLE_AFTER_S + 3.2)
    i = next(i for i, (now, _, _) in enumerate(samples) if now >= transition)
    period = 1 / live.DEFAULT_FPS
    assert samples[i - 1][1] > period
    assert samples[i][2] == 0
    if pattern != "still":
        assert samples[i][1] == pytest.approx(period)
    if pattern in ("animation", "slow"):
        j = i + 1 if pattern == "animation" else next(
            j for j, (now, _, _) in enumerate(samples) if now >= transition + .25
        )
        assert all(end == 0 for _, _, end in samples[:j])
        deadline = samples[j][0] + live.ANIMATION_PRIORITY_S
        assert all(end == pytest.approx(deadline) for _, _, end in samples[j:])
        assert modes[0] and not modes[-1]  # fallback switches controller during playback
    else:
        assert all(end == 0 for _, _, end in samples)
        assert samples[-1][1] > period


def test_previews_defer_capture_but_coalesce_art_and_make_progress(clock, monkeypatch):
    runner = make_runner()
    sender = runner._sender = live._Sender(runner)
    shots = []

    def preview(i, tabs, data, sources):
        shots.append((i, data["artwork_id"]))
        return data["artwork_id"].encode()

    def tick(t, art):
        clock.now = 100 + t
        data = {"has_media": True, "title": "A" if art == "a" else "B", "artwork_id": art}
        if 102 <= clock.now < 102.5:
            sender.prioritize_animation(clock.now)
        runner._refresh_cache({}, data, 1 / 16)

    monkeypatch.setattr(runner, "_preview_jpeg", preview)
    tick(0, "a")
    assert shots == [(0, "a"), (1, "a")]  # normal warm-up
    warm = list(sender.jobs.values())
    shots.clear()
    tick(2, "")  # a track change can precede its artwork
    assert all(job.cancelled for job in warm)
    tick(2.2, "b")
    tick(2.45, "b")
    assert shots == []
    tick(2.51, "b")  # repeated bursts cannot extend the same window
    assert shots == [(1, "b")]
    sender.jobs[1].confirmed = True
    tick(3.0, "b")
    assert shots == [(1, "b"), (0, "b")]


@pytest.mark.parametrize("turn", [False, True])
def test_queued_preview_waits_through_animation_or_yields_to_page_turn(clock, monkeypatch, turn):
    runner = make_runner()
    sender = runner._sender = live._Sender(runner)
    frame = Image.new("RGB", (480, 360))
    sent = []
    sender.shown = frame
    sender.cache(1, b"preview", urgent=True)
    clock.now += live.CACHE_UPDATE_S + .01  # overdue, even with a pending frame
    start = clock.now
    sender.prioritize_animation(start)
    sender.post(frame, force=turn)

    def show(image, previous):
        sent.append(("live", clock.now))
        return image

    def upload(index, jpeg):
        sent.append(("cache", clock.now))
        sender.stopping = True
        return True

    monkeypatch.setattr(runner, "_show", show)
    monkeypatch.setattr(runner, "_upload_cache", upload)
    monkeypatch.setattr(sender.cv, "wait", clock.wait)
    sender.run()
    assert sent == [("live", start), ("cache", start if turn else start + live.ANIMATION_PRIORITY_S)]
