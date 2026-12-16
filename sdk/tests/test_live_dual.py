"""Offline V6 tests for buffer selection based on acknowledged pixels, without page hints."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image, ImageOps

from neos75screen import Screen
from neos75screen.errors import DeviceLost, Timeout
from neos75screen.imaging import encode_jpeg
from neos75screen.live import runner as live

FB0, FB1 = 0x80001058, 0x800FE604


@pytest.fixture
def plain(monkeypatch):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(live, "time", SimpleNamespace(monotonic=lambda: clock.now, perf_counter=lambda: clock.now))
    screen = Mock(spec=Screen)
    screen.capabilities = SimpleNamespace(
        patch_version=6, hw_diag=True, direct_fb=True, region=True, max_region_pixels=86400,
        batch_region=True, solid_fill=True, max_frame_bytes=172804, host_pages=True,
    )
    screen.dual_hid_active = True
    screen.diag.return_value = SimpleNamespace(direct_fb=True, front_addr=FB1, lcd_l0_addr=FB1)
    for send in (screen.show_jpeg, screen.show_region, screen.show_regions, screen.fill_rects):
        send.return_value = SimpleNamespace(shown=True)
    runner = live.WidgetRunner(["plain.html", "other.html"], screen=screen, quality=84)
    runner._sending_page = screen.page = 0
    base = Image.linear_gradient("L").resize((480, 360)).convert("RGB")
    assert runner._show(base, None) is base
    screen.show_jpeg.assert_called_once_with(encode_jpeg(base, 84, optimize=True))
    screen.diag.assert_not_called()
    screen.reset_mock()
    runner._send_motion = True
    return runner, base, clock


def _moving(base, side=176):
    # Invert one tile-aligned textured square. Reverting it is also a non-solid update.
    box = (144, 48, 144 + side, 48 + side)
    frame = base.copy()
    frame.paste(ImageOps.invert(base.crop(box)), box)
    return frame


def _calls(screen):
    return [call[0] for call in screen.method_calls]


def test_crisp_canvas_waits_for_two_large_regions_then_flips_once(plain):
    runner, base, clock = plain
    screen = runner.screen
    frame = _moving(base)
    assert runner._show(frame, base) is frame
    assert _calls(screen) == ["show_region"]
    clock.now += 0.49
    assert runner._show(base, frame) is base
    # Only the first region was encoded at motion quality. The full canvas must remain crisp.
    screen.show_jpeg.assert_called_once_with(encode_jpeg(base, 84, optimize=True))
    assert runner._peek_soft(0) == (False, None)
    assert runner._show(frame, base) is frame
    assert runner._show(base, frame) is base
    assert _calls(screen) == ["show_region", "diag", "show_jpeg", "show_region", "show_region"]


def test_soft_full_frame_allows_immediate_flip_at_motion_quality(plain):
    runner, base, clock = plain
    screen = runner.screen
    full = ImageOps.invert(base)
    assert runner._show(full, base) is full
    assert runner._peek_soft(0) == (True, None)
    screen.reset_mock()
    clock.now += 0.03
    frame = _moving(full)
    assert runner._show(frame, full) is frame
    screen.show_jpeg.assert_called_once_with(encode_jpeg(frame, 64, optimize=True))
    assert runner._peek_soft(0) == (True, None)
    assert runner._show(full, frame) is full
    assert _calls(screen) == ["diag", "show_jpeg", "show_region"]


@pytest.mark.parametrize("front,lcd,direct", [
    (FB0, FB0, True), (0x80012340, 0x80012340, True), (FB1, FB0, True),
    (FB1, FB1, False), (None, None, False),
])
def test_keeps_regions_without_confirmed_fb1(plain, front, lcd, direct):
    runner, base, _ = plain
    screen = runner.screen
    if front is None:
        screen.diag.side_effect = Timeout("diag timed out")
    else:
        screen.diag.return_value = SimpleNamespace(direct_fb=direct, front_addr=front, lcd_l0_addr=lcd)
    frame = _moving(base)
    assert runner._show(frame, base) is frame
    assert runner._show(base, frame) is base
    assert runner._show(frame, base) is frame
    assert _calls(screen) == ["show_region", "diag", "show_region", "show_region"]


def test_diag_does_not_swallow_disconnect(plain):
    runner, base, _ = plain
    frame = _moving(base)
    assert runner._show(frame, base) is frame
    runner.screen.diag.side_effect = DeviceLost(OSError("disconnected"))
    with pytest.raises(DeviceLost):
        runner._show(base, frame)
    assert _calls(runner.screen) == ["show_region", "diag"]


def test_page_turn_during_probe_drops_old_canvas(plain):
    runner, base, _ = plain
    screen = runner.screen
    frame = _moving(base)
    assert runner._show(frame, base) is frame

    def turn():
        screen.page = 1
        return screen.diag.return_value

    screen.diag.side_effect = turn
    assert runner._show(base, frame) is None
    assert _calls(screen) == ["show_region", "diag"]
    assert runner.frames == runner.regions == 1


@pytest.mark.parametrize("gap,flip", [(0.49, True), (0.50, False)])
def test_gap_is_timed_from_confirmed_region_not_start(plain, gap, flip):
    runner, base, clock = plain
    screen = runner.screen
    frame = _moving(base)

    def send(*args):
        clock.now += 0.08
        return screen.show_region.return_value

    screen.show_region.side_effect = send
    assert runner._show(frame, base) is frame
    clock.now += gap
    assert runner._show(base, frame) is base
    assert _calls(screen) == ["show_region"] + (["diag", "show_jpeg"] if flip else ["show_region"])


@pytest.mark.parametrize("skip", ["v5", "single", "no_diag", "no_direct", "still", "native", "refine"])
def test_skips_ineligible_probes(plain, skip):
    runner, base, _ = plain
    screen = runner.screen
    screen.capabilities.patch_version = 5 if skip == "v5" else 6
    screen.dual_hid_active = skip != "single"
    screen.capabilities.hw_diag = skip != "no_diag"
    screen.capabilities.direct_fb = skip != "no_direct"
    runner._send_motion = skip != "still"
    runner._send_refine = skip == "refine"
    frame = _moving(base)
    if skip == "native":
        base.info["neos_media_key"], frame.info["neos_media_key"] = ("clip", 0), ("clip", 1)
    assert runner._show(frame, base) is frame
    assert runner._show(base, frame) is base
    assert _calls(screen) == ["show_region", "show_region"]


@pytest.mark.parametrize("interruption", ["small", "solid", "batch", "refine", "gap", "page"])
def test_interruption_restarts_large_region_streak(plain, interruption):
    runner, base, clock = plain
    screen = runner.screen
    frame = _moving(base)
    assert runner._show(frame, base) is frame
    clock.now += 0.03
    middle = frame
    if interruption == "small":
        middle = _moving(frame, 144)  # 20,736 px: motion quality, below the flip threshold.
        assert runner._show(middle, frame) is middle
    elif interruption == "solid":
        middle = frame.copy()
        middle.paste("red", (144, 48, 320, 224))
        assert runner._show(middle, frame) is middle
        screen.fill_rects.assert_called_once()
    elif interruption == "batch":
        middle = base.copy()
        middle.paste("white", (432, 16, 464, 48))
        assert runner._show(middle, frame) is middle
        assert len(screen.show_regions.call_args.args[0]) == 2
    elif interruption == "refine":
        runner._send_refine = True
        assert runner._show(frame, frame) is frame
        runner._send_refine = False
    elif interruption == "gap":
        clock.now += 0.50
    else:
        runner.index = runner._sending_page = screen.page = 1
    # Each interruption breaks continuity without consuming the one-shot probe.
    following = base if interruption == "solid" else _moving(middle)
    assert runner._show(following, middle) is following
    screen.diag.assert_not_called()
    assert _calls(screen)[-1] == "show_region"
    clock.now += 0.03
    assert runner._show(_moving(following), following) is not None
    assert _calls(screen)[-2:] == ["diag", "show_jpeg"]


def test_unconfirmed_large_region_does_not_qualify_as_motion(plain):
    runner, base, _ = plain
    screen = runner.screen
    frame = _moving(base)
    screen.show_region.return_value.shown = False
    assert runner._show(frame, base) is None
    assert runner.regions == 0
    screen.show_region.return_value.shown = True
    assert runner._show(frame, base) is frame
    assert _calls(screen) == ["show_region", "show_region"]
    assert runner._show(base, frame) is base
    assert _calls(screen)[-2:] == ["diag", "show_jpeg"]


def test_unconfirmed_flip_requires_fresh_canvas(plain):
    runner, base, _ = plain
    screen = runner.screen
    frame = _moving(base)
    assert runner._show(frame, base) is frame
    screen.show_jpeg.return_value.shown = False
    assert runner._show(base, frame) is None
    assert runner.frames == 1
    screen.show_jpeg.return_value.shown = True
    assert runner._show(base, None) is base
    assert runner._show(frame, base) is frame
    assert runner._show(base, frame) is base
    assert _calls(screen) == [
        "show_region", "diag", "show_jpeg", "show_jpeg", "show_region", "diag", "show_jpeg",
    ]
