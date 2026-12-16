"""Dirty-region detection for region frames."""
from __future__ import annotations

from PIL import Image, ImageDraw

from neos75screen.live.regions import FULL_SHARE, MAX_PIXELS, MAX_REGIONS, dirty_regions, live_regions


def canvas() -> Image.Image:
    return Image.new("RGB", (480, 360), (10, 10, 12))


def changed(box) -> Image.Image:  # noqa: ANN001
    img = canvas()
    ImageDraw.Draw(img).rectangle(box, fill=(255, 255, 255))
    return img


def valid(rects) -> bool:  # noqa: ANN001
    return all(w % 16 == 0 and h % 16 == 0 and x % 2 == 0 and y % 2 == 0 and x + w <= 480 and y + h <= 360
               for x, y, w, h in rects)


def test_no_previous_or_no_change() -> None:
    assert dirty_regions(None, canvas()) is None
    assert dirty_regions(canvas(), canvas()) == []


def test_small_change_is_one_aligned_region_covering_it() -> None:
    rects = dirty_regions(canvas(), changed((150, 147, 460, 180)))
    assert rects == [(144, 144, 320, 48)] and valid(rects)


def test_two_separate_changes_are_two_regions() -> None:
    img = changed((20, 20, 40, 40))
    ImageDraw.Draw(img).rectangle((400, 300, 420, 320), fill=(255, 0, 0))
    rects = dirty_regions(canvas(), img)
    assert len(rects) == 2 and valid(rects)
    assert any(x <= 20 and y <= 20 for x, y, _, _ in rects) and any(x <= 400 <= x + w for x, _, w, _ in rects)


def test_bottom_edge_keeps_whole_tiles_inside_the_canvas() -> None:
    rects = dirty_regions(canvas(), changed((10, 355, 20, 359)))
    assert rects == [(0, 344, 32, 16)] and valid(rects)


def test_large_change_prefers_a_full_frame() -> None:
    assert dirty_regions(canvas(), changed((0, 0, 400, 300))) is None


def test_a_single_changed_pixel_is_found() -> None:
    img = canvas()
    img.putpixel((237, 101), (11, 10, 12))          # one channel, one step
    rects = dirty_regions(canvas(), img)
    assert rects == [(224, 96, 16, 16)]


def test_sparse_clusters_merge_without_losing_single_channel_changes() -> None:
    points = [(20, 20), (84, 20), (180, 140), (244, 140), (410, 291), (410, 359)]
    img = canvas()
    for point in points:
        img.putpixel(point, (10, 11, 12))
    rects = dirty_regions(canvas(), img)
    assert rects and len(rects) <= MAX_REGIONS and valid(rects)
    assert max(w * h for _, _, w, h in rects) <= MAX_PIXELS
    assert sum(w * h for _, _, w, h in rects) <= img.width * img.height * FULL_SHARE
    for px, py in points:
        assert any(x <= px < x + w and y <= py < y + h for x, y, w, h in rects)


def test_bottom_edge_union_rounds_height_without_clipping() -> None:
    img = canvas()
    for point in [(0, 0), (470, 0), (0, 359), (470, 359), (470, 309)]:
        img.putpixel(point, (11, 10, 12))
    rects = dirty_regions(canvas(), img)
    assert valid(rects) and (464, 296, 16, 64) in rects


def test_individual_and_combined_area_limits() -> None:
    # One region over 40960, but still below the full-share budget.
    assert dirty_regions(canvas(), changed((0, 0, 319, 143))) is None
    img = changed((0, 0, 239, 159))
    draw = ImageDraw.Draw(img)
    draw.rectangle((256, 0, 479, 159), fill="white")
    draw.rectangle((0, 192, 79, 255), fill="white")
    assert dirty_regions(canvas(), img) is None


def test_live_regions_keep_tiny_edits_but_reject_widespread_repaint_noise() -> None:
    base = canvas()
    assert live_regions(None, base) == (None, base)
    tiny = base.copy()
    tiny.putpixel((9, 11), (11, 10, 12))
    assert live_regions(base, tiny) == ([(0, 0, 16, 16)], tiny)

    # Simulate a moving image, a tiny independent indicator and a composited background.
    frame = Image.new("RGB", base.size, (9, 12, 11))
    ImageDraw.Draw(frame).ellipse((157, 59, 322, 224), fill="white")
    frame.putpixel((444, 39), (10, 10, 16))
    assert dirty_regions(base, frame) is None
    rects, shown = live_regions(base, frame)
    assert rects == [(432, 32, 16, 16), (144, 48, 192, 192)]
    assert shown.getpixel((444, 39)) == (10, 10, 16)
    assert shown.getpixel((145, 50)) == (9, 12, 11)  # also copy subtle changes inside each JPEG
    assert shown.getpixel((0, 0)) == (10, 10, 12)
    assert frame.getpixel((0, 0)) == (9, 12, 11) and base.getpixel((240, 142)) == (10, 10, 12)
    assert live_regions(shown, frame) == ([], shown)


def test_live_regions_trim_only_empty_padding_and_preserve_even_origins() -> None:
    base = canvas()
    frame = base.copy()
    ImageDraw.Draw(frame).ellipse((157, 59, 322, 224), fill="white")
    assert live_regions(base, frame) == ([(152, 56, 176, 176)], frame)
    # A one-channel edit in the left margin must prevent horizontal trimming.
    frame.putpixel((151, 100), (10, 11, 12))
    assert live_regions(base, frame) == ([(144, 56, 192, 176)], frame)
    frame.putpixel((424, 359), (10, 11, 12))
    rects, shown = live_regions(base, frame)
    assert valid(rects) and shown is frame
    result = base.copy()
    for x, y, w, h in rects:
        result.paste(frame.crop((x, y, x + w, y + h)), (x, y))
    assert result == frame


def test_slow_fade_accumulates_against_last_sent_background() -> None:
    shown = canvas()
    for step in range(1, 10):
        frame = Image.new("RGB", shown.size, (10 + step, 10, 12))
        frame.putpixel((16, 18), (100 + step * 5, 10, 12))
        rects, shown = live_regions(shown, frame)
        if step % 4:
            assert rects == [(16, 16, 16, 16)]
        else:
            assert rects is None and shown is frame
        assert shown.getpixel((16, 18)) == frame.getpixel((16, 18))
        assert shown.getpixel((0, 0)) == (10 + step - step % 4, 10, 12)
