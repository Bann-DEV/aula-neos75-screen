"""Comprehensive Unicorn tests for Firmware Patch v5 Infra features:
- Direct LCD double-buffered scan-out + VSYNC flip + rt_flush_cb suppression
- Zero-copy 4-byte aligned RX + 1-byte fallback
- Batch region JPEG stream ('U','M') with atomic validation + hardware DMA2D
- Hardware DMA2D solid rectangle fill stream ('U','F') with arbitrary coordinates
- RAM-only live PWM backlight (A5 3B 08) + auto-restore on hide/LEAVE/timeout
- Hardware button/hold events (A5 3B ... 23) + swallow/passthrough + test injection (A5 3B 31)
- Read-only hardware diagnostics (A5 3B 09)
"""
import struct
import zlib

import pytest

from emulator import (CACHE_BASE, CACHE_BYTES, FB0_BASE, FB1_BASE, REGION_BYTES, REGION_RGB,
                      REG_LCD_L0_ADDR, Machine)
from test_cache_pipeline import cache_stream, done_statuses, knob, pattern, set_pages, variant_jpeg
from test_runtime import checksum, frame_done, full_canvas, jpeg_stream, minimal_jpeg, packets, region_stream, upload


def a5_cmd(sub: int, args: bytes = b'') -> bytes:
    p = bytearray([0xa5, 0x3b, 0, len(args) + 2, 0, sub, *args])
    p.append(~sum(p[1:]) & 0xff)
    return bytes(p)


def send_cmd(m: Machine, sub: int, args: bytes = b'') -> bytes:
    before = len(m.sent)
    m.hid(a5_cmd(sub, args))
    for _ in range(6):
        m.gui()
        if len(m.sent) > before and any(r[0] == 0xa5 and r[1] == 0x3b and r[5] == sub for r in m.sent[before:]):
            break
    reply = [r for r in m.sent[before:] if r[0] == 0xa5 and r[1] == 0x3b and r[5] == sub][-1]
    checksum(reply)
    return reply


def batch_stream(items: list[tuple[int, int, int, int, bytes]], *, flags: int = 0, pad_byte: int = 0) -> bytes:
    out = bytearray([ord('U'), ord('M'), len(items), flags])
    for x, y, w, h, jpg in items:
        out += struct.pack('>HHHHI', x, y, w, h, len(jpg)) + jpg
        pad = (-len(jpg)) & 3
        if pad:
            out += bytes([pad_byte]) * pad
    return bytes(out)


def fill_stream(rects: list[tuple[int, int, int, int, int]]) -> bytes:
    out = bytearray(b'UF' + struct.pack('>H', len(rects)))
    for x, y, w, h, color in rects:
        out += struct.pack('>HHHHH', x, y, w, h, color)
    return bytes(out)


# --- Direct FB, VSYNC double-buffering & flush_cb suppression ---------------------------------------

def test_direct_fb_ping_pong_vsync_flips_and_flush_cb_suppression():
    m = Machine(); m.decode_pattern = 'input'
    # Before ENTER: rt_flush_cb delegates to stock_flush_cb and does not call flush_ready directly.
    m.call('rt_flush_cb', 0x80060000, 0, 0)
    assert m.symbols['stock_flush_cb'] in m.calls and not m.flush_ready_calls

    m.control(2)
    # ENTER clears FB1 and flips LCD to FB1; FB0 stays ready as back buffer.
    assert m.state().front == FB1_BASE and m.state().back == FB0_BASE
    assert m.lcd_flips[-1] == FB1_BASE
    assert struct.unpack('<I', m.uc.mem_read(REG_LCD_L0_ADDR, 4))[0] == FB1_BASE

    # While active: rt_flush_cb suppresses stock_flush_cb and immediately calls flush_ready(disp_drv).
    m.calls.clear()
    m.call('rt_flush_cb', 0x80060000, 0, 0)
    assert m.symbols['stock_flush_cb'] not in m.calls and m.flush_ready_calls == [0x80060000]

    # Full frame 1 decodes into off-screen FB0 and flips LCD atomically to FB0.
    j1 = variant_jpeg(b'frame1')
    upload(m, b'UB' + struct.pack('>HHH', 480, 360, 1) + b'\0' + struct.pack('>I', len(j1)) + j1, 0x5a)
    for _ in range(3): m.gui()
    assert frame_done(m)[6] == 1
    assert m.state().front == FB0_BASE and m.state().back == FB1_BASE and m.lcd_flips[-1] == FB0_BASE
    assert bytes(m.uc.mem_read(FB0_BASE, 8)) == pattern(j1)
    assert m.decode_calls[-1][0] == 0x800d4200 + 16  # 4-byte aligned zero-copy!

    # Full frame 2 decodes into off-screen FB1 and flips LCD atomically to FB1.
    j2 = variant_jpeg(b'frame2')
    upload(m, b'UB' + struct.pack('>HHH', 480, 360, 1) + b'\0' + struct.pack('>I', len(j2)) + j2, 0x5a)
    for _ in range(3): m.gui()
    assert frame_done(m)[6] == 1
    assert m.state().front == FB1_BASE and m.state().back == FB0_BASE and m.lcd_flips[-1] == FB1_BASE
    assert bytes(m.uc.mem_read(FB1_BASE, 8)) == pattern(j2)

    # LEAVE copies current visible FB1 -> FB0 via DMA2D and restores LCD->L[0].ADDR to FB0 (zero flash!).
    m.control(3)
    assert not m.state().active and m.state().front == FB0_BASE
    assert m.lcd_flips[-1] == FB0_BASE
    assert struct.unpack('<I', m.uc.mem_read(REG_LCD_L0_ADDR, 4))[0] == FB0_BASE
    assert bytes(m.uc.mem_read(FB0_BASE, 8)) == pattern(j2)

    # After LEAVE: rt_flush_cb passes through to stock_flush_cb again.
    m.calls.clear(); m.flush_ready_calls.clear()
    m.call('rt_flush_cb', 0x80060000, 0, 0)
    assert m.symbols['stock_flush_cb'] in m.calls and not m.flush_ready_calls


def test_cached_knob_entry_skips_black_clear_for_zero_flash():
    m = Machine(); full_canvas(m); m.decode_pattern = 'input'
    set_pages(m, 2)
    j = variant_jpeg(b'instant')
    upload(m, cache_stream(0, j), 0x5a); m.gui()
    knob(m, -1)  # leave to stock page 6
    assert not m.state().active
    m.uc.mem_write(0x200044ad, b'\x05')  # stock page 6
    flips_before = len(m.lcd_flips)
    ops_before = len(m.dma2d_ops)
    knob(m, 1)   # CW into host page 0 (cached!)
    assert m.state().active and m.state().page == 0
    # Exactly 1 flip straight to decoded cached frame, 0 black DMA2D fills!
    assert len(m.lcd_flips) == flips_before + 1
    assert not [op for op in m.dma2d_ops[ops_before:] if op[0] == 'fill']
    assert bytes(m.uc.mem_read(m.state().front, 8)) == pattern(j)


def test_one_byte_first_packet_falls_back_to_aligned_decode():
    m = Machine(); m.control(2); m.decode_pattern = 'input'
    j = variant_jpeg(b'unaligned1b')
    data = b'UB' + struct.pack('>HHH', 480, 360, 1) + b'\0' + struct.pack('>I', len(j)) + j
    # Send BA start, then 1-byte first packet so rx_off stays 0 -> fallback copy aligns JPEG to RX.
    m.hid(b'\xba\x06\xaa\x5a' + struct.pack('>I', len(data))); m.gui()
    m.hid(b'\xba\x01' + data[:1]); m.gui()
    pos = 1
    while pos < len(data):
        n = min(62, len(data) - pos)
        m.hid(b'\xba' + bytes([n]) + data[pos:pos + n]); m.gui()
        pos += n
    for _ in range(3): m.gui()
    assert frame_done(m)[6] == 1 and m.state().rx_off == 0
    assert m.decode_calls[-1][0] == 0x800d4200  # aligned fallback!
    assert bytes(m.uc.mem_read(m.state().front, 8)) == pattern(j)


# --- Batch region frames ('U','M') ------------------------------------------------------------------

def test_batch_region_updates_multiple_rectangles_in_one_stream():
    m = Machine(); full_canvas(m); m.decode_pattern = 'input'
    front = m.state().front
    before = bytes(m.uc.mem_read(front, 480 * 360 * 2))
    j1 = minimal_jpeg(32, 16)
    j2 = minimal_jpeg(16, 32)
    com = b'\xff\xfe\x00\x05XYZ'
    j2 = j2[:2] + com + j2[2:]
    j3 = minimal_jpeg(48, 16)
    j3 = j3[:2] + b'\xff\xfe\x00\x04AB' + j3[2:]
    items = [(0, 0, 32, 16, j1), (100, 40, 16, 32, j2), (432, 344, 48, 16, j3)]
    ops_before = len(m.dma2d_ops)
    decodes_before = len(m.decode_calls)
    upload(m, batch_stream(items), 0x5a)
    for _ in range(4): m.gui()
    assert frame_done(m)[6] == 1 and m.state().ok == 2
    assert len(m.dma2d_ops) == ops_before + 3
    assert len(m.decode_calls) == decodes_before + 3
    # Every JPEG in the batch was decoded in-place from 4-byte-aligned RX (zero memcpy!).
    for call in m.decode_calls[decodes_before:]:
        assert (call[0] & 3) == 0 and call[0] >= 0x800d4200 + 16 and call[3] == REGION_RGB
    expect = bytearray(before)
    for x, y, w, h, j in items:
        word = struct.pack('<H', zlib.crc32(j) & 0xffff)
        for r in range(h):
            o = ((y + r) * 480 + x) * 2
            expect[o:o + w * 2] = word * w
    assert bytes(m.uc.mem_read(front, 480 * 360 * 2)) == bytes(expect)


@pytest.mark.parametrize('bad_case', ['zero_count', 'too_many', 'bad_flags', 'bad_geom_second',
                                      'bad_jpeg_second', 'bad_pad', 'no_canvas'])
def test_batch_region_is_validated_atomically_before_any_pixel_write(bad_case):
    m = Machine()
    if bad_case != 'no_canvas':
        full_canvas(m)
    else:
        m.control(2)
    front = m.state().front
    before = bytes(m.uc.mem_read(front, 480 * 360 * 2))
    ops_before = len(m.dma2d_ops)
    decodes_before = len(m.decode_calls)
    j16 = minimal_jpeg(16, 16)
    if bad_case == 'zero_count':
        data = b'UM\x00\x00' + b'\x00' * 16
        expect_err = 3
    elif bad_case == 'too_many':
        data = batch_stream([(0, 0, 16, 16, j16)] * 9)
        expect_err = 3
    elif bad_case == 'bad_flags':
        data = batch_stream([(0, 0, 16, 16, j16)], flags=1)
        expect_err = 3
    elif bad_case == 'bad_geom_second':
        data = batch_stream([(0, 0, 16, 16, j16), (1, 0, 16, 16, j16)])
        expect_err = 3
    elif bad_case == 'bad_jpeg_second':
        bad_j = minimal_jpeg(16, 16, dc_counts=(1, 2))
        data = batch_stream([(0, 0, 16, 16, j16), (16, 0, 16, 16, bad_j)])
        expect_err = 2
    elif bad_case == 'bad_pad':
        j_odd = j16[:2] + b'\xff\xfe\x00\x04XY' + j16[2:]
        assert len(j_odd) % 4 != 0
        data = batch_stream([(0, 0, 16, 16, j_odd)], pad_byte=0x55)
        expect_err = 3
    else:
        data = batch_stream([(0, 0, 16, 16, j16)])
        expect_err = 6
    upload(m, data, 0x5a); m.gui()
    assert frame_done(m)[6] == expect_err
    assert len(m.dma2d_ops) == ops_before and len(m.decode_calls) == decodes_before
    assert bytes(m.uc.mem_read(front, 480 * 360 * 2)) == before


# --- Hardware DMA2D solid rectangle fill ('U','F') --------------------------------------------------

def test_solid_fill_draws_arbitrary_odd_rectangles_via_dma2d():
    m = Machine(); full_canvas(m)
    front = m.state().front
    before = bytes(m.uc.mem_read(front, 480 * 360 * 2))
    # Spectrum-like bars including odd coordinates and 1px hairline!
    rects = [
        (3, 5, 7, 11, 0xf800),     # red
        (15, 200, 1, 100, 0x07e0), # 1px vertical green bar
        (400, 355, 80, 5, 0x001f), # bottom-right blue strip
    ]
    ops_before = len(m.dma2d_ops)
    upload(m, fill_stream(rects), 0x5a)
    for _ in range(3): m.gui()
    assert frame_done(m)[6] == 1 and m.state().ok == 2
    assert len(m.dma2d_ops) == ops_before + 3
    expect = bytearray(before)
    for x, y, w, h, color in rects:
        row = struct.pack('<H', color) * w
        for r in range(h):
            o = ((y + r) * 480 + x) * 2
            expect[o:o + w * 2] = row
    assert bytes(m.uc.mem_read(front, 480 * 360 * 2)) == bytes(expect)


@pytest.mark.parametrize('bad_case', ['zero_count', 'too_many', 'oob', 'zero_w', 'trailing', 'no_canvas'])
def test_solid_fill_is_validated_atomically(bad_case):
    m = Machine()
    if bad_case != 'no_canvas':
        full_canvas(m)
    else:
        m.control(2)
    front = m.state().front
    before = bytes(m.uc.mem_read(front, 480 * 360 * 2))
    ops_before = len(m.dma2d_ops)
    if bad_case == 'zero_count':
        data = b'UF\x00\x00' + b'\x00' * 10; expect_err = 3
    elif bad_case == 'too_many':
        data = fill_stream([(0, 0, 1, 1, 0)] * 129); expect_err = 3
    elif bad_case == 'oob':
        data = fill_stream([(0, 0, 10, 10, 0xffff), (475, 0, 6, 10, 0xffff)]); expect_err = 3
    elif bad_case == 'zero_w':
        data = fill_stream([(0, 0, 10, 10, 0xffff), (10, 10, 0, 5, 0xffff)]); expect_err = 3
    elif bad_case == 'trailing':
        data = fill_stream([(0, 0, 10, 10, 0xffff)]) + b'\x00'; expect_err = 3
    else:
        data = fill_stream([(0, 0, 10, 10, 0xffff)]); expect_err = 6
    upload(m, data, 0x5a); m.gui()
    assert frame_done(m)[6] == expect_err
    assert len(m.dma2d_ops) == ops_before
    assert bytes(m.uc.mem_read(front, 480 * 360 * 2)) == before


# --- RAM-only Live PWM Backlight (A5 3B 08) ---------------------------------------------------------

def test_live_backlight_control_and_automatic_safety_restore():
    m = Machine()
    m.uc.mem_write(m.addrs.get('ADDR_BRIGHTNESS', 0x20004790), b'\x07')  # stock 70%
    # Refused while disarmed
    r = send_cmd(m, 0x08, b'\x28')
    assert r[6:9] == bytes([0xee, 70, 0]) and not m.backlight_calls

    m.control(2)
    # 0% (screen off), 35% (PWM), 100% (full)
    for pct in (0, 35, 100):
        r = send_cmd(m, 0x08, bytes([pct]))
        assert r[6:9] == bytes([0, pct, 1])
    assert m.backlight_calls == [0, 35, 100]

    # Out-of-range rejected without changing active percent
    r = send_cmd(m, 0x08, bytes([101]))
    assert r[6:9] == bytes([0xee, 100, 1])

    # Explicit restore via 0xFF
    r = send_cmd(m, 0x08, b'\xff')
    assert r[6:9] == bytes([0, 70, 0])
    assert m.backlight_calls[-1] == 70 and m.state().bl_override == 0

    # Auto-restore on LEAVE
    send_cmd(m, 0x08, b'\x0f')
    assert m.state().bl_override == 1 and m.backlight_calls[-1] == 15
    m.control(3)
    assert m.state().bl_override == 0 and m.backlight_calls[-1] == 70

    # Auto-restore on knob hide (turning off slot onto stock page)
    m.control(2); send_cmd(m, 0x08, b'\x00')
    assert m.backlight_calls[-1] == 0
    knob(m, 1)
    assert not m.state().active and m.state().bl_override == 0 and m.backlight_calls[-1] == 70

    # Auto-restore on host timeout while hidden with override set
    send_cmd(m, 0x08, b'\x14')
    assert m.state().bl_override == 1 and m.backlight_calls[-1] == 20
    m.advance(10000)
    assert not m.state().armed and m.state().bl_override == 0 and m.backlight_calls[-1] == 70
    # Zero flash save calls throughout!
    assert 0x17a1c not in m.calls and 0x179d8 not in m.calls


# --- Hardware Button & Hold Events (0x23) + Injection (0x31) ----------------------------------------

def test_button_events_swallow_when_active_or_takeover_and_passthrough_on_stock():
    m = Machine()
    # Disarmed: button goes straight to stock_key, no 0x23 event.
    m.call('rt_key', 0x0a)
    assert m.addrs.get('FN_STOCK_KEY', 0x1d094) in m.calls
    assert not [r for r in m.sent if r[0] == 0xa5 and r[5] == 0x23]

    # Active host page: press & hold are reported as 0x23 with taken=1 and swallowed from stock!
    m.control(2); m.calls.clear(); m.sent.clear()
    for code, expect_btn, expect_act in (
        (0x0a, 3, 1), (0x02, 3, 2), (0x1b, 0, 2), (0x0b, 1, 2), (0x09, 2, 2),
        (0x08, 4, 1), (0x03, 4, 2), (0x04, 5, 1), (0x05, 6, 1), (0x06, 7, 1), (0x53, 9, 1),
    ):
        m.call('rt_key', code); m.gui()
        ev = [r for r in m.sent if r[0] == 0xa5 and r[5] == 0x23][-1]
        checksum(ev)
        assert ev[6:10] == bytes([expect_btn, expect_act, code, 1])
    assert m.addrs.get('FN_STOCK_KEY', 0x1d094) not in m.calls

    # Hidden on stock page without takeover: reported with taken=0 and passed through to stock_key!
    knob(m, 1); assert not m.state().active and m.state().armed
    m.calls.clear(); m.sent.clear()
    m.call('rt_key', 0x0a); m.gui()
    ev = [r for r in m.sent if r[0] == 0xa5 and r[5] == 0x23][-1]
    assert ev[6:10] == bytes([3, 1, 0x0a, 0])
    assert m.addrs.get('FN_STOCK_KEY', 0x1d094) in m.calls

    # Hidden on stock page WITH takeover: reported with taken=1 and swallowed!
    send_cmd(m, 0x07, b'\x01')
    m.calls.clear(); m.sent.clear()
    m.call('rt_key', 0x02); m.gui()
    ev = [r for r in m.sent if r[0] == 0xa5 and r[5] == 0x23][-1]
    assert ev[6:10] == bytes([3, 2, 0x02, 1])
    assert m.addrs.get('FN_STOCK_KEY', 0x1d094) not in m.calls

    # PC button test injection (sub 0x31)
    m.sent.clear()
    r = send_cmd(m, 0x31, bytes([3, 6]))
    assert r[6] == 0
    for _ in range(3): m.gui()
    ev = [x for x in m.sent if x[0] == 0xa5 and x[5] == 0x23][-1]
    assert ev[6:10] == bytes([3, 2, 0x02, 1])
    assert send_cmd(m, 0x31, bytes([10, 0]))[6] == 0xee
    assert send_cmd(m, 0x31, bytes([3, 2]))[6] == 0xee


# --- Read-only Hardware Diagnostics (A5 3B 09) ------------------------------------------------------

def test_hw_diag_reports_live_counters_and_registers():
    m = Machine(); full_canvas(m)
    send_cmd(m, 0x08, b'\x2a')
    upload(m, fill_stream([(0, 0, 10, 10, 0x1234)]), 0x5a)
    for _ in range(3): m.gui()
    r = send_cmd(m, 0x09)
    fields = struct.unpack_from('<BBBBIIIIIBB', r, 6)
    direct, bl_ov, bl_pct, stock_pct, ov_cnt, dma_ops, flips, lcd_l0, front, r_peak, t_peak = fields
    assert direct == 1 and bl_ov == 1 and bl_pct == 42 and stock_pct == 50
    assert ov_cnt == 0 and dma_ops == m.state().dma2d_ops and dma_ops >= 2
    assert flips == m.state().flips and flips >= 2
    assert lcd_l0 == front == m.state().front
    assert r_peak >= 1 and t_peak >= 1


def test_stock_gui_v5_zero_flash_writes_end_to_end():
    """Run real stock LVGL + v5 runtime through full frame, batch region, solid fill, live backlight, and LEAVE."""
    from stock_gui import StockGUI

    g = StockGUI('release')
    g.bootstrap()
    g.trace.clear()
    cfg_before = bytes(g.uc.mem_read(0x7f000, 0x1000))
    g.control(2)
    for _ in range(3): g.gui()
    assert g.state().active == 1 and g.state().front == FB1_BASE

    # Upload full frame, batch regions, solid fill, and live PWM backlight
    j_full = minimal_jpeg(480, 360)
    full_stream = b'UB' + struct.pack('>HHH', 480, 360, 1) + b'\0' + struct.pack('>I', len(j_full)) + j_full
    upload(g, full_stream, 0x5a)
    for _ in range(4): g.gui()
    assert g.state().ok == 1 and g.state().front == FB0_BASE

    j1 = minimal_jpeg(32, 16)
    j2 = minimal_jpeg(16, 16)
    upload(g, batch_stream([(0, 0, 32, 16, j1), (64, 32, 16, 16, j2)]), 0x5a)
    for _ in range(4): g.gui()
    assert g.state().ok == 2

    upload(g, fill_stream([(10, 10, 20, 4, 0xf800), (40, 10, 20, 4, 0x07e0)]), 0x5a)
    for _ in range(4): g.gui()
    assert g.state().ok == 3

    # Live PWM backlight 25% -> auto-restored on LEAVE, zero config flash writes
    g.hid(a5_cmd(0x08, b'\x19'))
    for _ in range(3): g.gui()
    assert g.state().bl_override == 1 and g.state().bl_percent == 25

    g.control(3)
    for _ in range(3): g.gui()
    assert g.state().active == 0 and g.state().bl_override == 0
    assert g.state().front == FB0_BASE
    assert bytes(g.uc.mem_read(0x7f000, 0x1000)) == cfg_before
    assert not [t for t in g.trace if t['kind'] == 'config_call']
