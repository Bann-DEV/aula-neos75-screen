"""Which parts of a widget frame changed: rectangles for region frames (`Screen.show_region`).

The frame is compared with the last frame sent, in 16x16 tiles (whole JPEG MCUs, as region frames require).
Changed tiles are grouped into connected clusters; each cluster's bounding box is one region. When the
regions together are a large share of the screen a full frame is cheaper, and the caller sends that instead.
"""
from __future__ import annotations

import heapq
from collections.abc import Sequence

from PIL import Image, ImageChops

TILE = 16
FULL_SHARE = 0.45          # changed area above this share of the screen: send a full frame
MAX_REGIONS = 4            # maximum rectangles sent per update
MAX_PIXELS = 40960         # firmware limit per region (81920 bytes beside the canvas; the page cache follows)
_ZERO_TILE_ROW = bytes(TILE * 3)
# A composited repaint can shift thousands of samples by 1–3. On large HTML
# updates only, retry below one step of even the finest RGB565 channel (green).
_IGNORE_ROUNDOFF = bytes(4) + bytes(range(4, 256))

Rect = tuple[int, int, int, int]   # x, y, w, h


def changed_tiles(previous: Image.Image, current: Image.Image) -> set[tuple[int, int]]:
    """(column, row) of every 16x16 tile that differs (the last row may be a partial tile)."""
    return _tiles(_difference(previous, current))


def _difference(previous: Image.Image, current: Image.Image) -> Image.Image:
    # RGB, not greyscale: a one-step change in one channel would round to 0 in L
    prev_rgb = previous if previous.mode == "RGB" else previous.convert("RGB")
    curr_rgb = current if current.mode == "RGB" else current.convert("RGB")
    return ImageChops.difference(prev_rgb, curr_rgb)


def _tiles(diff: Image.Image, *, ignore_roundoff: bool = False) -> set[tuple[int, int]]:
    box = diff.getbbox()
    if box is None:
        return set()
    w, h = diff.size
    c0, r0 = box[0] // TILE, box[1] // TILE
    c1, r1 = -(-box[2] // TILE), -(-box[3] // TILE)
    if not ignore_roundoff and c1 - c0 == 1 and r1 - r0 == 1:
        return {(c0, r0)}
    x0, y0 = c0 * TILE, r0 * TILE
    x1, y1 = min(w, c1 * TILE), min(h, r1 * TILE)
    pixels = diff.crop((x0, y0, x1, y1)).tobytes()
    sub = memoryview(pixels.translate(_IGNORE_ROUNDOFF) if ignore_roundoff else pixels)
    stride = (x1 - x0) * 3
    tiles: set[tuple[int, int]] = set()
    for r in range(r0, r1):
        ry0 = r * TILE - y0
        ry1 = min(h, (r + 1) * TILE) - y0
        for c in range(c0, c1):
            cx0 = (c * TILE - x0) * 3
            tw3 = (min(w, (c + 1) * TILE) - c * TILE) * 3
            zero = _ZERO_TILE_ROW if tw3 == TILE * 3 else _ZERO_TILE_ROW[:tw3]
            for ry in range(ry0, ry1):
                off = ry * stride + cx0
                if sub[off:off + tw3] != zero:
                    tiles.add((c, r))
                    break
    return tiles


def _clusters(tiles: set[tuple[int, int]]) -> list[set[tuple[int, int]]]:
    left, groups = set(tiles), []
    while left:
        stack, group = [left.pop()], set()
        while stack:
            c, r = stack.pop()
            group.add((c, r))
            for n in ((c + dc, r + dr) for dc in (-1, 0, 1) for dr in (-1, 0, 1)):
                if n in left:
                    left.remove(n)
                    stack.append(n)
        groups.append(group)
    return groups


def _rect(group: set[tuple[int, int]], size: tuple[int, int]) -> Rect:
    w, h = size
    x0 = min(c for c, _ in group) * TILE
    y0 = min(r for _, r in group) * TILE
    x1 = min(w, (max(c for c, _ in group) + 1) * TILE)
    y1 = min(h, (max(r for _, r in group) + 1) * TILE)
    return _bounds(x0, y0, x1, y1, h)


def _bounds(x0: int, y0: int, x1: int, y1: int, height: int) -> Rect:
    # Round the height, including when joining a regular tile with a bottom-edge tile.
    h = ((y1 - y0 + TILE - 1) // TILE) * TILE
    return x0, min(y0, height - h), x1 - x0, h


def _coalesce(rects: list[Rect], height: int, *, max_pixels: int = MAX_PIXELS,
              max_regions: int = MAX_REGIONS) -> list[Rect]:
    """Prefer the pair costing the fewest extra pixels. Keep IDs stable to discard stale heap entries."""
    boxes = dict(enumerate(sorted(rects)))
    candidates = []

    def offer(i: int, j: int) -> None:
        x, y, w, h = boxes[i]
        u, v, a, b = boxes[j]
        joined = _bounds(min(x, u), min(y, v), max(x + w, u + a), max(y + h, v + b), height)
        area = joined[2] * joined[3]
        if area <= max_pixels and joined[1] >= 0:
            heapq.heappush(candidates, (area - w * h - a * b, i, j, joined))

    for j in boxes:
        for i in range(j):
            offer(i, j)
    next_id = len(boxes)
    while candidates:
        cost, i, j, joined = heapq.heappop(candidates)
        if i not in boxes or j not in boxes:
            continue
        if len(boxes) <= max_regions and cost >= 0:
            break
        del boxes[i], boxes[j]
        boxes[next_id] = joined
        for k in boxes:
            if k != next_id:
                offer(k, next_id)
        next_id += 1
    return list(boxes.values())


def dirty_regions(previous: Image.Image | None, current: Image.Image, *,
                  max_pixels: int = MAX_PIXELS, max_regions: int = MAX_REGIONS) -> list[Rect] | None:
    """[] if nothing changed, the regions to send, or None when a full frame is the better choice."""
    if previous is None or previous.size != current.size:
        return None
    return _regions(changed_tiles(previous, current), current.size,
                    max_pixels=max_pixels, max_regions=max_regions)


def _regions(tiles: set[tuple[int, int]], size: tuple[int, int], *,
             max_pixels: int = MAX_PIXELS, max_regions: int = MAX_REGIONS) -> list[Rect] | None:
    if not tiles:
        return []
    width, height = size
    # V5 firmware raises max_pixels to 86,400 (50% of 480x360) and batches regions in one UM packet;
    # scale the full-frame cutoff accordingly so large center animations + small HUD tiles stay regional.
    full_share = FULL_SHARE if max_pixels <= MAX_PIXELS else 0.56
    if len(tiles) * TILE * TILE > full_share * width * height:
        return None
    rects = [_rect(group, size) for group in _clusters(tiles)]
    if any(y < 0 or w % TILE or w * h > max_pixels for _, y, w, h in rects):
        return None
    if len(rects) > 1:
        rects = _coalesce(rects, height, max_pixels=max_pixels, max_regions=max_regions)
    area = sum(w * h for _, _, w, h in rects)
    if len(rects) > max_regions or area > full_share * width * height:
        return None
    return sorted(rects, key=lambda r: (r[1], r[0]))


def _trim_padding(diff: Image.Image, rect: Rect) -> Rect:
    """Remove a tile's worth of unchanged padding while keeping JPEG sizes aligned.

    The screen accepts even origins. A 166 px record straddles two tile
    boundaries, so shifting its origin by 8 saves a whole row and column.
    """
    x, y, w, h = rect
    if w == h == TILE:
        return rect
    box = diff.crop((x, y, x + w, y + h)).getbbox()
    if not box:
        return rect
    half = TILE // 2
    if box[0] >= half and box[2] <= w - half:
        x, w = x + half, w - TILE
    if box[1] >= half and box[3] <= h - half:
        y, h = y + half, h - TILE
    return x, y, w, h


def live_regions(previous: Image.Image | None, current: Image.Image, *,
                 max_pixels: int = MAX_PIXELS, max_regions: int = MAX_REGIONS) -> tuple[list[Rect] | None, Image.Image]:
    """Plan an HTML update and the comparison image to use *only* after it succeeds."""
    if previous is None or previous.size != current.size:
        return None, current
    diff = _difference(previous, current)
    exact = _regions(_tiles(diff), current.size, max_pixels=max_pixels, max_regions=max_regions)
    area = current.width * current.height if exact is None else sum(w * h for _, _, w, h in exact)
    if area <= max_pixels:
        if exact:
            exact = [_trim_padding(diff, rect) for rect in exact]
        return exact, current

    # An almost unchanged background can join distant moving objects into one oversized box.
    rects = _regions(_tiles(diff, ignore_roundoff=True), current.size,
                     max_pixels=max_pixels, max_regions=max_regions)
    if rects is None or sum(w * h for _, _, w, h in rects) >= area:
        return exact, current
    if not rects:
        return [], previous
    # Keep unsent pixels at their last acknowledged values so slow fades accumulate.
    # Neither input can be mutated: both can still be in use by the renderer or the mirror.
    canvas = previous.copy()
    for x, y, w, h in rects:
        canvas.paste(current.crop((x, y, x + w, y + h)), (x, y))
    return rects, canvas


def solid_fill_rects(frame: Image.Image, rects: Sequence[Rect],
                     previous: Image.Image | None = None) -> list[tuple[int, int, int, int, int]] | None:
    """If every rectangle in `rects` (tightened to its exact pixel diff box when `previous` is given)
    has a uniform solid color in `frame`, return DMA2D `(x, y, w, h, rgb565)` entries so v5 firmware can
    fill them directly at 1px precision without JPEG encode/decode; else None."""
    if not rects:
        return None
    rgb = frame if frame.mode == "RGB" else frame.convert("RGB")
    compare = previous is not None and previous.size == rgb.size
    out: list[tuple[int, int, int, int, int]] = []
    for x, y, w, h in rects:
        tx, ty, tw, th = x, y, w, h
        if compare:
            box = (x, y, x + w, y + h)
            sub_box = _difference(previous.crop(box), rgb.crop(box)).getbbox()
            if sub_box is None:
                continue
            tx, ty = x + sub_box[0], y + sub_box[1]
            tw, th = sub_box[2] - sub_box[0], sub_box[3] - sub_box[1]
        extrema = rgb.crop((tx, ty, tx + tw, ty + th)).getextrema()
        if len(extrema) != 3 or any(lo != hi for lo, hi in extrema):
            return None
        r, g, b = extrema[0][0], extrema[1][0], extrema[2][0]
        color = ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)
        out.append((tx, ty, tw, th, color))
    return out or None
