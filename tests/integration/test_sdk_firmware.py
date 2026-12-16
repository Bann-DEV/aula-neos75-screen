"""End-to-end check: the real SDK code talks to the real patched firmware machine code (unicorn emulator).

Every report the SDK writes goes into the patch's HID entry points; the GUI hook then runs and whatever the
firmware sends back is handed to the SDK. Peripherals (JPEG hardware, LVGL) are the emulator's stubs, so this
proves the wire protocol and state machine agree, not the hardware behaviour.

Run from the repository root with the firmware venv (which has unicorn) after `pip install -e sdk`:
    firmware\\.venv\\Scripts\\python -m pytest tests/integration
"""
from __future__ import annotations

import io
import os
import sys
from pathlib import Path

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "firmware"), str(ROOT / "firmware" / "tests")]

import make_patch  # noqa: E402
from emulator import BUILD, Machine  # noqa: E402  (firmware test harness)
from neos75screen import Screen  # noqa: E402
from neos75screen.transport import MockTransport  # noqa: E402

GUI_PASSES_PER_REPORT = 6


def connect(variant: str = "dev", *, build_dir: Path | None = None) -> tuple[Screen, Machine]:
    machine = Machine(variant, build_dir=build_dir)

    def responder(report: bytes):
        before = len(machine.sent)
        machine.hid(report)
        for _ in range(GUI_PASSES_PER_REPORT):
            machine.gui()
        return machine.sent[before:]

    # No keepalive thread: it would run the (not thread-safe) emulator while a test pokes it directly.
    return Screen(MockTransport(responder), keepalive=False), machine


def gradient(w: int, h: int) -> Image.Image:
    img = Image.new("RGB", (w, h))
    img.putdata([((x * 255) // max(w - 1, 1), (y * 255) // max(h - 1, 1), (x ^ y) & 255)
                 for y in range(h) for x in range(w)])
    return img


@pytest.mark.parametrize("variant", ["dev", "release"])
def test_hello_matches_firmware(variant: str) -> None:
    screen, _ = connect(variant)
    hello = screen.hello()
    assert hello.realtime
    assert (hello.canvas_w, hello.canvas_h) == (480, 360)
    assert (hello.image_w, hello.image_h) == (480, 360)  # v2: realtime page covers the whole panel
    assert hello.patch_version >= 2
    assert hello.max_frame_bytes == 172804
    assert hello.buffers >= 1


@pytest.mark.parametrize("version", make_patch.RELEASE_VERSIONS)
def test_selected_release_can_show_full_and_region_frames(tmp_path: Path, version: int) -> None:
    from neos75screen.imaging import encode_jpeg

    source = Path(os.getenv("NEOS75_USB_BUILD") or BUILD) / "neos75_rt_release.bin"
    target, stock, _ = make_patch.unpatch_to_stock(source.read_bytes().ljust(make_patch.APP_SIZE, b"\xff"))
    if target not in make_patch.release_targets(version):
        pytest.skip(f"V{version} was never released for {target.name}")
    variant = make_patch.RELEASE_VARIANTS[version]
    image, _ = make_patch.build(stock, variant, tmp_path)
    assert make_patch.digest(image) == make_patch.approved_sha(target, stock, version=version)
    screen, machine = connect(variant, build_dir=tmp_path)
    hello = screen.hello()
    profile = make_patch.RELEASES[version]
    assert (hello.patch_version, hello.flags, hello.flags2) == (version, profile.flags, profile.flags2)
    assert screen.show(Image.new("RGB", (480, 360), "black")).shown
    tile = encode_jpeg(Image.new("RGB", (64, 32), "red"), 85)
    assert screen.show_region(tile, 96, 48).shown
    state = machine.state()
    if version < 5:
        assert machine.invalidated[-1] == (state.image, (96, 48, 159, 79))
        canvas = state.rgb
    else:
        canvas = state.front
    # The emulated decoder writes one incrementing word per pair of pixels.
    for row in (0, 31):
        offset = canvas + ((48 + row) * 480 + 96) * 2
        expected = 0xa0000000 + row * 32
        assert machine.uc.mem_read(offset, 4) == expected.to_bytes(4, "little")
    screen.leave()


def test_enter_status_leave() -> None:
    screen, machine = connect()
    screen.hello()
    screen.enter()
    assert machine.state().active
    status = screen.status()
    assert status.frames_ok == 0
    screen.leave()
    assert not machine.state().active


@pytest.mark.parametrize("size", [(2, 2), (16, 16), (64, 64), (100, 100)])
def test_rgb565_frames_cross_block_boundaries(size: tuple[int, int]) -> None:
    screen, machine = connect()
    screen.hello()
    w, h = size
    raw = bytes((i * 37) & 255 for i in range(w * h * 2))
    result = screen.show_rgb565(raw, width=w, height=h)
    assert result.status == 1, result
    st = machine.state()
    assert (st.width, st.height) == size
    assert st.ok == 1 and st.errors == 0


def test_full_canvas_jpeg_from_pillow() -> None:
    screen, machine = connect()
    screen.hello()
    result = screen.show(gradient(480, 360), quality=90)
    assert result.status == 1, result
    st = machine.state()
    assert (st.width, st.height) == (480, 360)
    assert st.jpeg_len > 4096  # several BA blocks with CRC and ACK


@pytest.mark.parametrize("size", [(320, 320), (2, 2), (480, 2), (2, 360), (160, 120)])
def test_smaller_jpeg_frames_still_accepted(size: tuple[int, int]) -> None:
    buf = io.BytesIO()
    gradient(*size).save(buf, "JPEG", quality=85)
    screen, machine = connect()
    screen.hello()
    assert screen.show_jpeg(buf.getvalue()).status == 1
    st = machine.state()
    assert (st.width, st.height) == size


@pytest.mark.parametrize("size", [(482, 360), (480, 362)])
def test_frames_larger_than_canvas_rejected(size: tuple[int, int]) -> None:
    from neos75screen import protocol as p

    buf = io.BytesIO()
    gradient(*size).save(buf, "JPEG", quality=50)
    screen, machine = connect()
    screen.hello()
    screen.enter()
    before = machine.state().errors
    # Bypass the SDK's own size check on purpose: the firmware must reject it by itself.
    try:
        result = screen._show_stream(0x5A, p.build_jpeg_stream(buf.getvalue(), *size))
        assert result.status != 1, result
    except Exception:
        pass
    assert machine.state().errors == before + 1
    assert machine.state().ok == 0


@pytest.mark.parametrize("subsampling", ["4:4:4", "4:2:2", "4:2:0"])
def test_jpeg_subsampling_modes(subsampling: str) -> None:
    screen, _ = connect()
    screen.hello()
    result = screen.show(gradient(480, 360), subsampling=subsampling)
    assert result.status == 1, result


def test_square_image_is_letterboxed_into_canvas() -> None:
    screen, machine = connect()
    screen.hello()
    assert screen.show(gradient(320, 320), fit="contain").status == 1
    assert (machine.state().width, machine.state().height) == (480, 360)


def test_stream_of_frames() -> None:
    screen, machine = connect()
    screen.hello()
    frames = [gradient(480, 360).rotate(angle) for angle in (0, 180)] + [gradient(480, 360)]
    stats = screen.stream(frames)
    assert machine.state().ok == len(frames)
    assert stats is not None


def test_decode_failure_is_reported_and_next_frame_works() -> None:
    screen, machine = connect()
    screen.hello()
    machine.decode_success = False
    with pytest.raises(Exception):
        result = screen.show(gradient(64, 64))
        if result.status != 1:
            raise RuntimeError(result)
    machine.decode_success = True
    assert screen.show(gradient(64, 64)).status == 1


def test_jpeg_bytes_round_trip_size() -> None:
    buf = io.BytesIO()
    gradient(320, 320).save(buf, "JPEG", quality=80)
    screen, machine = connect()
    screen.hello()
    assert screen.show_jpeg(buf.getvalue()).status == 1
    assert machine.state().jpeg_len > 0


@pytest.mark.parametrize("variant", ["dev", "release"])
def test_keyboard_status_from_firmware_ram(variant: str) -> None:
    screen, machine = connect(variant)
    raw = bytearray(26)
    raw[13], raw[14], raw[16] = 2, 73, 4
    machine.uc.mem_write(0x20004660, bytes(raw))
    assert screen.capabilities.telemetry
    status = screen.keyboard()
    assert (status.raw, status.battery, status.charging, status.connection) == (bytes(raw), 73, True, "2.4g")


def test_region_frames_from_the_sdk() -> None:
    from neos75screen import FrameRejected
    from neos75screen.imaging import encode_jpeg
    screen, machine = connect("dev")
    assert screen.capabilities.region
    patch = encode_jpeg(Image.new("RGB", (64, 32), "red"), 85)
    with pytest.raises(FrameRejected) as rejected:          # no full frame shown yet
        screen.show_region(patch, 96, 48)
    assert rejected.value.status == 6
    assert screen.show(Image.new("RGB", (480, 360), "black")).shown
    result = screen.show_region(patch, 96, 48)
    assert result.shown
    assert machine.dma2d_ops[-1][0] == "copy"
    assert machine.dma2d_ops[-1][1] == machine.state().front + (48 * 480 + 96) * 2
    assert (machine.dma2d_ops[-1][3], machine.dma2d_ops[-1][4]) == (64, 32)
    with pytest.raises(ValueError, match="multiples of 16"):
        screen.show_region(encode_jpeg(Image.new("RGB", (40, 32)), 85), 0, 0)
    with pytest.raises(ValueError):
        screen.show_region(patch, 440, 0)                    # past the right edge


def test_single_symbol_dc_jpeg_sanitized_accepted_by_rt_jpeg() -> None:
    import io
    from neos75screen.imaging import encode_jpeg
    screen, machine = connect("dev")
    assert screen.show(Image.new("RGB", (480, 360), "black")).shown
    # Verify firmware rt_jpeg() directly rejects raw un-sanitized 1-symbol DC JPEG from Pillow optimize=True.
    raw_buf = io.BytesIO()
    Image.new("RGB", (16, 16), (0, 255, 0)).save(raw_buf, "JPEG", quality=80, subsampling="4:2:0", optimize=True)
    raw_1dc = raw_buf.getvalue()
    machine.uc.mem_write(0x800D4200, raw_1dc)
    assert machine.call("rt_jpeg", 0x800D4200, len(raw_1dc), 16, 16) == 0
    # Solid green 16x16 emits a 1-symbol chroma DC table under optimize=True; ensure_min_dc_huffman pads it
    # to 2 symbols and the real Thumb-2 rt_jpeg() validator in firmware accepts both UR and UC.
    patch = encode_jpeg(Image.new("RGB", (16, 16), (0, 255, 0)), 80, optimize=True)
    result = screen.show_region(patch, 16, 16)
    assert result.shown and machine.state().errors == 0
    screen.set_pages(2)
    full_gray = encode_jpeg(Image.new("RGB", (480, 360), (128, 128, 128)), 80, optimize=True)
    assert screen.cache_page(1, full_gray).shown and machine.state().errors == 0


def test_v5_batch_fill_backlight_diag_and_button_end_to_end() -> None:
    from neos75screen import ButtonEvent
    from neos75screen.imaging import encode_jpeg

    screen, machine = connect("release")
    hello = screen.hello()
    assert hello.patch_version == 6 and hello.flags == 255 and hello.dual_hid
    assert not screen.dual_hid_active  # this mock offers only interrupt OUT
    assert hello.direct_fb and hello.batch_region and hello.solid_fill
    assert hello.live_backlight and hello.button_events and hello.hw_diag
    assert hello.max_region_pixels == 86400

    assert screen.show(Image.new("RGB", (480, 360), "black")).shown

    # Batch regions ('UM') in one round-trip
    p1 = encode_jpeg(Image.new("RGB", (32, 16), "red"), 85)
    p2 = encode_jpeg(Image.new("RGB", (16, 32), "blue"), 85)
    ops_before = len(machine.dma2d_ops)
    assert screen.show_regions([(p1, 0, 0), (p2, 64, 32)]).shown
    assert len(machine.dma2d_ops) == ops_before + 2

    # Oversized v5 single region (> 40960 px v4 limit, <= 86400 px v5 limit): 288x288 = 82944 px
    big = encode_jpeg(Image.new("RGB", (288, 288), "green"), 80)
    assert screen.show_region(big, 0, 0).shown

    # Hardware DMA2D solid fill ('UF') with odd 1px coordinates
    ops_before = len(machine.dma2d_ops)
    assert screen.fill_rects([(3, 5, 7, 11, 0xF800), (100, 200, 1, 50, 0x07E0)]).shown
    assert len(machine.dma2d_ops) == ops_before + 2
    assert bytes(machine.uc.mem_read(machine.state().front + (5 * 480 + 3) * 2, 2)) == b"\x00\xf8"

    # RAM-only live PWM backlight (08) + hardware diagnostics (09)
    machine.uc.mem_write(0x20004790, b"\x06")  # stock 60%
    bl = screen.set_backlight(25)
    assert bl.percent == 25 and bl.override is True
    diag = screen.diag()
    assert diag.direct_fb is True and diag.backlight_override is True
    assert diag.backlight_percent == 25 and diag.stock_backlight_percent == 60
    assert diag.overflow_count == 0 and diag.dma2d_ops >= 4 and diag.flips >= 2
    assert diag.lcd_l0_addr == diag.front_addr == machine.state().front

    bl_restored = screen.set_backlight(None)
    assert bl_restored.percent == 60 and bl_restored.override is False

    # Hardware button test injection (31 -> 23 ButtonEvent)
    received: list[ButtonEvent] = []
    screen.on_button(received.append)
    screen.inject_button(3, hold=True)
    for _ in range(4):
        machine.gui()
    # Pump any remaining reports from machine into transport
    events = [ev for ev in screen.events(timeout=0.05) if isinstance(ev, ButtonEvent)]
    assert events and events[-1] == ButtonEvent(button=3, action=2, raw_code=0x02, taken=True)
    screen.close()
