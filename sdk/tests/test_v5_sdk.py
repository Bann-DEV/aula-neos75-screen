"""Unit and service tests for Firmware Patch v5 SDK, renderer, HTTP API, and CLI support."""
from __future__ import annotations

import json
import queue
import struct
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from neos75screen import (BacklightStatus, ButtonEvent, FrameRejected, HwDiag, Screen,
                          constants as c, protocol as p)
from neos75screen.errors import ForbiddenPacket, ProtocolError
from neos75screen.guard import PacketGuard
from neos75screen.imaging import encode_jpeg
from neos75screen.live.regions import dirty_regions, live_regions, solid_fill_rects
from neos75screen.live.runner import WidgetRunner
from neos75screen.service import cli
from neos75screen.service.client import Client
from neos75screen.service.engine import Engine
from neos75screen.service.paths import Settings
from neos75screen.service.server import Service
from neos75screen.transport import MockTransport

from fake_device import FakeScreen


def _connect_v5(**kw) -> tuple[Screen, FakeScreen, MockTransport]:
    kw.setdefault("keyboard_status", bytes(26))
    fake = FakeScreen(profile="v5", **kw)
    transport = MockTransport(fake)
    fake.attach(transport)
    screen = Screen.open(transport, keepalive=False)
    return screen, fake, transport


# --- Protocol, PacketGuard & FakeScreen v5 ---------------------------------------------------------

def test_v5_hello_and_extended_capabilities() -> None:
    screen, fake, _ = _connect_v5()
    try:
        h = screen.capabilities
        assert h.realtime and h.knob and h.patch_version == 5 and h.flags == 0xFF
        assert h.ext_caps and h.direct_fb and h.batch_region and h.solid_fill
        assert h.live_backlight and h.button_events and h.hw_diag
        assert h.max_region_bytes == 172800 and h.max_region_pixels == 86400
        assert h.cache_pool_bytes == 172800 and h.rx_ring_slots == 64
        assert screen.set_pages(3) == 0
        assert screen.cache_slot_bytes == (172800 // 3) & ~3
    finally:
        screen.close()
        fake.stop()


def test_guard_allows_v5_commands_and_rejects_bad_args() -> None:
    guard = PacketGuard()
    # Allowed v5 packets
    for report in (
        p.build_realtime(c.RT_BACKLIGHT, bytes([0])),
        p.build_realtime(c.RT_BACKLIGHT, bytes([100])),
        p.build_realtime(c.RT_BACKLIGHT, bytes([c.BACKLIGHT_RESTORE])),
        p.build_realtime(c.RT_DIAG),
        p.build_realtime(c.RT_INJECT_BUTTON, bytes([0, 0])),
        p.build_realtime(c.RT_INJECT_BUTTON, bytes([9, 6])),
    ):
        guard.check(report)

    # Rejected malformed / out-of-range packets
    for bad in (
        p.build_realtime(c.RT_BACKLIGHT, bytes([101])),
        p.build_realtime(c.RT_BACKLIGHT, bytes([0xFE])),
        p.build_realtime(c.RT_BACKLIGHT),
        p.build_realtime(c.RT_DIAG, bytes([0])),
        p.build_realtime(c.RT_INJECT_BUTTON, bytes([10, 0])),
        p.build_realtime(c.RT_INJECT_BUTTON, bytes([3, 1])),
        p.build_realtime(c.RT_INJECT_BUTTON, bytes([3])),
    ):
        with pytest.raises(ForbiddenPacket):
            guard.check(bad)


def test_v5_batch_regions_solid_fill_backlight_diag_and_buttons() -> None:
    screen, fake, transport = _connect_v5()
    try:
        assert screen.show(Image.new("RGB", (480, 360), (0, 0, 0))).shown
        # Oversized v5 region (288x288 = 82944 px > v4 40960 px limit)
        big = encode_jpeg(Image.new("RGB", (288, 288), (0, 128, 0)), 80)
        assert screen.show_region(big, 0, 0).shown

        # Batch regions ('UM') send multiple JPEGs in ONE BA stream start!
        j1 = encode_jpeg(Image.new("RGB", (32, 16), (255, 0, 0)), 85)
        j2 = encode_jpeg(Image.new("RGB", (16, 32), (0, 0, 255)), 85)
        starts_before = sum(1 for r in transport.written if r[:3] == b"\xba\x06\xaa")
        assert screen.show_regions([(j1, 0, 0), (j2, 64, 32)]).shown
        starts_after = sum(1 for r in transport.written if r[:3] == b"\xba\x06\xaa")
        assert starts_after == starts_before + 1
        assert fake.panel.getpixel((4, 4))[0] > 200
        assert fake.panel.getpixel((68, 40))[2] > 200

        # Hardware DMA2D solid fill ('UF') with odd 1px coordinates
        assert screen.fill_rects([(3, 5, 7, 11, 0xF800), (100, 200, 1, 50, 0x07E0)]).shown
        assert fake.panel.getpixel((3, 5)) == (248, 0, 0)
        assert fake.panel.getpixel((100, 220)) == (0, 252, 0)

        # Live PWM backlight (08) + hardware diagnostics (09)
        fake.stock_bl_percent = 70
        st = screen.set_backlight(30)
        assert st == BacklightStatus(30, True)
        diag = screen.diag()
        assert isinstance(diag, HwDiag)
        assert diag.direct_fb is True and diag.backlight_override is True
        assert diag.backlight_percent == 30 and diag.stock_backlight_percent == 70
        assert diag.dma2d_ops >= 5 and diag.flips >= 2 and diag.overflow_count == 0

        assert screen.set_backlight(None) == BacklightStatus(70, False)
        assert screen.set_backlight(0) == BacklightStatus(0, True)

        # Button event callback + injection (31 -> 23)
        got: list[ButtonEvent] = []
        done = threading.Event()
        screen.on_button(lambda ev: (got.append(ev), done.set()))
        screen.inject_button(3, hold=True)
        assert done.wait(1.0)
        assert got == [ButtonEvent(button=3, action=2, raw_code=0x02, taken=True)]
        assert got[0].action_name == "hold"

        # LEAVE auto-restores stock backlight
        screen.leave()
        assert fake.bl_override is False and fake.bl_percent == 70
    finally:
        screen.close(leave=False)
        fake.stop()


def test_v4_screen_refuses_v5_only_methods_and_falls_back_show_regions() -> None:
    fake = FakeScreen(profile="v2-knob", host_pages=True, knob_takeover=True, region=True)
    transport = MockTransport(fake)
    fake.attach(transport)
    screen = Screen.open(transport, keepalive=False)
    try:
        assert not screen.capabilities.ext_caps
        assert screen.capabilities.max_region_pixels == 40960
        with pytest.raises(ProtocolError):
            screen.set_backlight(50)
        with pytest.raises(ProtocolError):
            screen.diag()
        with pytest.raises(ProtocolError):
            screen.inject_button(3)
        with pytest.raises(ProtocolError):
            screen.fill_rects([(0, 0, 10, 10, 0xFFFF)])
        # show_regions falls back cleanly to sequential show_region on v4!
        assert screen.show(Image.new("RGB", (480, 360), "black")).shown
        j1 = encode_jpeg(Image.new("RGB", (16, 16), "red"), 85)
        j2 = encode_jpeg(Image.new("RGB", (16, 16), "blue"), 85)
        starts_before = sum(1 for r in transport.written if r[:3] == b"\xba\x06\xaa")
        assert screen.show_regions([(j1, 0, 0), (j2, 32, 0)]).shown
        starts_after = sum(1 for r in transport.written if r[:3] == b"\xba\x06\xaa")
        assert starts_after == starts_before + 2
    finally:
        screen.close()
        fake.stop()


# --- Regions & WidgetRunner v5 acceleration --------------------------------------------------------

def test_regions_v5_limits_and_solid_fill_detector() -> None:
    a = Image.new("RGB", (480, 360), (0, 0, 0))
    b = a.copy()
    # 6 disjoint 16x16 patches: exceeds v4 MAX_REGIONS=4, fits v5 MAX_BATCH_REGIONS=8!
    draw = ImageDraw.Draw(b)
    coords = [(0, 0), (96, 0), (192, 0), (288, 0), (384, 0), (464, 336)]
    for x, y in coords:
        draw.rectangle((x, y, x + 15, y + 15), fill=(248, 0, 0))
    r_v4 = dirty_regions(a, b, max_pixels=40960, max_regions=4)
    r_v5 = dirty_regions(a, b, max_pixels=86400, max_regions=8)
    assert r_v5 is not None and len(r_v5) == 6
    assert r_v4 is None or len(r_v4) <= 4

    fills = solid_fill_rects(b, r_v5)
    assert fills is not None and len(fills) == 6
    assert all(col == 0xF800 for *_, col in fills)

    # Non-solid pixel inside one rect disables solid_fill_rects
    b.putpixel((2, 2), (0, 255, 0))
    assert solid_fill_rects(b, r_v5) is None


def test_widget_runner_uses_solid_fill_and_batch_region_on_v5(tmp_path: Path) -> None:
    dummy_page = tmp_path / "p.html"
    dummy_page.write_text("<html></html>", encoding="utf-8")
    calls: list[tuple[str, int]] = []

    class FakeV5RunnerScreen:
        capabilities = SimpleNamespace(
            region=True, batch_region=True, solid_fill=True, direct_fb=True, max_region_pixels=86400,
            max_frame_bytes=172804, host_pages=False, page_cache=False, telemetry=False,
        )
        ack_window = 1

        def show_jpeg(self, jpeg: bytes):
            calls.append(("full", len(jpeg)))
            return SimpleNamespace(shown=True)

        def show_region(self, jpeg: bytes, x: int, y: int):
            calls.append(("region", len(jpeg)))
            return SimpleNamespace(shown=True)

        def show_regions(self, regions):
            calls.append(("batch", len(regions)))
            return SimpleNamespace(shown=True)

        def fill_rects(self, rects):
            calls.append(("fill", len(rects)))
            return SimpleNamespace(shown=True)

    runner = WidgetRunner([dummy_page], screen=FakeV5RunnerScreen())
    assert runner.screen.ack_window == 3
    base = Image.new("RGB", (480, 360), (0, 0, 0))
    shown = runner._show(base, None)
    assert shown is base and calls[-1][0] == "full"

    # Two solid-colored changed rects -> hardware DMA2D solid fill ('UF')!
    solid_next = base.copy()
    ImageDraw.Draw(solid_next).rectangle((16, 16, 47, 31), fill=(255, 0, 0))
    ImageDraw.Draw(solid_next).rectangle((200, 100, 231, 115), fill=(0, 255, 0))
    shown = runner._show(solid_next, shown)
    assert shown is not None and calls[-1] == ("fill", 2)

    # Two textured (non-solid) changed rects -> single batch region ('UM')!
    tex_next = solid_next.copy()
    for dx in range(16):
        tex_next.putpixel((64 + dx, 64), (dx * 15, 40, 200))
        tex_next.putpixel((300 + dx, 200), (200, dx * 15, 40))
    shown = runner._show(tex_next, shown)
    assert shown is not None and calls[-1] == ("batch", 2)

    # Legacy (non-direct_fb) screens stay on ack_window = 2.
    class FakeV4RunnerScreen:
        capabilities = SimpleNamespace(region=True, batch_region=False, solid_fill=False,
                                       direct_fb=False, max_region_pixels=65536, max_frame_bytes=172804)
        ack_window = 1
    assert WidgetRunner([dummy_page], screen=FakeV4RunnerScreen()).screen.ack_window == 2


def test_v5_regions_keep_large_center_cover_regional_and_sender_backpressure_wakes() -> None:
    from neos75screen.live import regions
    from neos75screen.live.runner import _Sender

    # A 256x288 center cover (~73.7k px) + 80x48 mini-spec (~3.8k px) + 1 tile (~78.3k px > 45% of 480x360)
    # must still stay regional on v5 (max_pixels=86400) while falling back on v4 (max_pixels=40960).
    a = Image.new("RGB", (480, 360), (10, 12, 18))
    b = a.copy()
    ImageDraw.Draw(b).rectangle((112, 16, 367, 303), fill=(180, 70, 50))
    ImageDraw.Draw(b).rectangle((384, 16, 463, 63), fill=(80, 190, 120))
    assert regions.dirty_regions(a, b, max_pixels=40960, max_regions=4) is None
    v5_rects = regions.dirty_regions(a, b, max_pixels=86400, max_regions=8)
    assert v5_rects is not None and len(v5_rects) == 2

    # Sender backpressure: arm_slot_wake returns True while a frame is queued and sets runner._wake on pop.
    gate = threading.Event()
    entered = threading.Event()

    class DummyRunner:
        _wake = threading.Event()
        _cache_blocked = False
        _hidden = False
        late_frames = 0
        frames = 0
        regions = 0
        _sending_page = None
        log = staticmethod(lambda *_: None)

        def _still_on(self, _page):
            return True

        def _show(self, frame, _prev):
            entered.set()
            gate.wait(2)
            return frame

    r = DummyRunner()
    sender = _Sender(r)
    sender.start()
    try:
        sender.post(a, True)
        assert entered.wait(2)
        sender.post(b, False)
        assert sender.arm_slot_wake() is True
        assert not r._wake.is_set()
        gate.set()
        assert r._wake.wait(2)
    finally:
        sender.stop()


def test_motion_adaptive_jpeg_quality_and_crisp_refinement(tmp_path: Path) -> None:
    from neos75screen.live import runner as runner_mod
    from neos75screen.live.runner import _Sender

    dummy_page = tmp_path / "p.html"
    dummy_page.write_text("<html></html>", encoding="utf-8")

    # Build rich textured RGB images so q=64 vs q=84 produces a clear byte-size delta.
    def _make_textured(seed: int) -> Image.Image:
        img = Image.new("RGB", (480, 360))
        px = img.load()
        for y in range(360):
            for x in range(480):
                px[x, y] = (
                    (x * 7 + y * 3 + seed * 53) & 255,
                    ((x ^ y) * 5 + seed * 97) & 255,
                    (x * 11 + y * 13 + seed * 31) & 255,
                )
        return img

    img_a = _make_textured(1)
    img_b = _make_textured(2)
    sent: list[tuple[str, int, tuple[int, int] | None]] = []

    class FakeScreen:
        capabilities = SimpleNamespace(
            region=True, batch_region=True, solid_fill=True, direct_fb=True,
            max_region_pixels=86400, max_frame_bytes=172804,
            host_pages=False, page_cache=False, telemetry=False,
        )
        ack_window = 1

        def show_jpeg(self, jpeg: bytes):
            sent.append(("full", len(jpeg), None))
            return SimpleNamespace(shown=True)

        def show_region(self, jpeg: bytes, x: int, y: int):
            sent.append(("region", len(jpeg), (x, y)))
            return SimpleNamespace(shown=True)

        def show_regions(self, regs):
            sent.append(("batch", sum(len(j) for j, _, _ in regs), None))
            return SimpleNamespace(shown=True)

        def fill_rects(self, rects):
            sent.append(("fill", len(rects), None))
            return SimpleNamespace(shown=True)

    runner = WidgetRunner([dummy_page], screen=FakeScreen(), quality=84, log=lambda *_: None)

    # 1) Initial page entry (shown is None) must be full quality and never soft.
    shown = runner._show(img_a, None)
    assert shown is img_a
    full_crisp_a = len(encode_jpeg(img_a, 84, optimize=True))
    assert sent[-1] == ("full", full_crisp_a, None)
    assert runner._peek_soft(None) == (False, None)

    # 2) Small regional update (< 20,000 px) stays full quality and never marks soft.
    small_change = img_a.copy()
    small_change.paste(img_b.crop((0, 0, 64, 64)), (0, 0))
    shown = runner._show(small_change, shown)
    assert shown is not None
    small_crisp = len(encode_jpeg(small_change.crop((0, 0, 64, 64)), 84, optimize=True))
    assert sent[-1] == ("region", small_crisp, (0, 0))
    assert runner._peek_soft(None) == (False, None)

    # 3) Large regional motion (224x240 = 53,760 px >= 20,000) drops to motion_q = 64.
    big_region = shown.copy()
    big_region.paste(img_b.crop((112, 48, 336, 288)), (112, 48))
    shown = runner._show(big_region, shown)
    assert shown is not None
    reg_soft = len(encode_jpeg(big_region.crop((112, 48, 336, 288)), 64, optimize=True))
    reg_crisp = len(encode_jpeg(big_region.crop((112, 48, 336, 288)), 84, optimize=True))
    assert reg_soft < reg_crisp * 0.85
    assert sent[-1] == ("region", reg_soft, (112, 48))
    assert runner._peek_soft(None) == (False, (112, 48, 336, 288))
    due_now, wait_s = runner._soft_due(None, runner._soft_at + 0.05)
    assert due_now is False and wait_s is not None and 0.15 <= wait_s <= 0.21
    assert runner._soft_due(None, runner._soft_at + runner_mod.REFINE_SETTLE_S + 0.01) == (True, None)

    # 4) Still-frame refinement sends ONE crisp region of the soft box and clears soft state.
    runner._send_refine = True
    try:
        shown = runner._show(shown, shown)
    finally:
        runner._send_refine = False
    assert sent[-1] == ("region", reg_crisp, (112, 48))
    assert runner._peek_soft(None) == (False, None)

    # Half-tile offsets across frames produced an invalid 328x128 refinement in the Hi-Fi player.
    runner._mark_soft(None, False, [(136, 128, 320, 128), (144, 128, 320, 128)])
    runner._send_refine = True
    try:
        shown = runner._show(shown, shown)
    finally:
        runner._send_refine = False
    padded = encode_jpeg(shown.crop((136, 128, 472, 256)), 84, optimize=True)
    assert sent[-1] == ("region", len(padded), (136, 128))

    # 5) Full-screen scene switch (shown is not None -> rects is None) drops to motion_q = 64,
    # stays soft through tiny crisp ticks, and refines even when a tiny tick arrives at settle time.
    shown = runner._show(img_b, shown)
    full_soft_b = len(encode_jpeg(img_b, 64, optimize=True))
    full_crisp_b = len(encode_jpeg(img_b, 84, optimize=True))
    assert full_soft_b < full_crisp_b * 0.85
    assert sent[-1] == ("full", full_soft_b, None)
    assert runner._peek_soft(None) == (True, None)

    # A tiny 48x48 update (like a mini-spectrum bar) renders crisp without clearing _soft_full.
    tiny_tick = img_b.copy()
    tiny_tick.paste(img_a.crop((416, 16, 464, 64)), (416, 16))
    shown = runner._show(tiny_tick, shown)
    assert sent[-1][0] == "region" and sent[-1][2] == (416, 16)
    assert runner._peek_soft(None) == (True, None)

    # If a brand-new full scene switch arrives on a refine tick, skip refine and stay fast!
    runner._send_refine = True
    try:
        shown = runner._show(img_a, shown)
    finally:
        runner._send_refine = False
    full_soft_a = len(encode_jpeg(img_a, 64, optimize=True))
    assert sent[-1] == ("full", full_soft_a, None)
    assert runner._peek_soft(None) == (True, None)

    # Next tiny tick with refine=True refines the full screen at full quality (including tiny tick).
    tiny_tick_a = img_a.copy()
    tiny_tick_a.paste(img_b.crop((416, 16, 464, 64)), (416, 16))
    runner._send_refine = True
    try:
        shown = runner._show(tiny_tick_a, shown)
    finally:
        runner._send_refine = False
    assert sent[-1] == ("full", len(encode_jpeg(tiny_tick_a, 84, optimize=True)), None)
    assert runner._peek_soft(None) == (False, None)

    # 6) _Sender refine clears _refine_inflight cleanly (both on send and when preempted).
    sender = _Sender(runner)
    sender.start()
    try:
        sender.shown = shown
        runner._mark_soft(None, True, None)
        runner._mark_refine_inflight()
        sender.post(shown, False, None, pacing=None, refine=True)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and runner._peek_soft(None) != (False, None):
            time.sleep(0.01)
        assert runner._peek_soft(None) == (False, None)
        assert runner._refine_inflight is False
    finally:
        sender.stop()

    # 7) Low-quality pages (<= MOTION_QUALITY_FLOOR) and out_dir renders never downgrade.
    out_runner = WidgetRunner([dummy_page], out_dir=tmp_path / "out", quality=84, log=lambda *_: None)
    assert out_runner._show(img_a, None) is img_a
    assert out_runner._show(img_b, img_a) is img_b
    assert out_runner._peek_soft(None) == (False, None)
    assert len((tmp_path / "out" / "0002_p.jpg").read_bytes()) == full_crisp_b

    low_sent: list[int] = []

    class LowScreen(FakeScreen):
        def show_jpeg(self, jpeg: bytes):
            low_sent.append(len(jpeg))
            return SimpleNamespace(shown=True)

    low_runner = WidgetRunner([dummy_page], screen=LowScreen(), quality=58, log=lambda *_: None)
    low_shown = low_runner._show(img_a, None)
    low_runner._show(img_b, low_shown)
    assert low_runner._peek_soft(None) == (False, None)
    assert low_sent[-1] == len(encode_jpeg(img_b, 58, optimize=True))


# --- Service Engine, HTTP API & CLI v5 endpoints ---------------------------------------------------

def test_service_v5_backlight_diag_button_and_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    monkeypatch.setenv("NEOS75_HOME", str(tmp_path))
    pages_path = tmp_path / "pages.json"
    pages_path.write_text(json.dumps({"pages": ["neos_clock"]}), encoding="utf-8")
    settings_path = tmp_path / "settings.json"
    engine = Engine(settings=Settings(run_on_start=False), fake=True, config=pages_path,
                    settings_path=settings_path, log_stdout=False)
    service = Service(engine, port=0, token="v5-tok", discovery=tmp_path / "service.json")
    service.start_background()
    try:
        # Attach a live v5 fake screen directly so we don't need Chromium in unit tests
        screen, fake, _ = _connect_v5()
        try:
            screen.enter()
            engine._screen = screen
            engine.device_info = engine._describe_device(screen)
            engine.device_state = "connected"
            engine.visible = True
            screen.on_button(engine._on_button)

            client = Client(service.port, service.token)
            st = client.get("/api/status")
            caps = st["device"]["capabilities"]
            assert caps["patch_version"] == 5 and caps["direct_fb"] is True
            assert caps["batch_region"] is True and caps["solid_fill"] is True
            assert caps["live_backlight"] is True and caps["button_events"] is True and caps["hw_diag"] is True
            assert caps["max_region_bytes"] == 172800 and caps["rx_ring_slots"] == 64

            # Backlight PUT + SSE event + status mirror + visibility-leave auto-restore
            ev_q = engine.bus.subscribe()
            bl = client.put("/api/screen/backlight", {"percent": 40})
            assert bl["ok"] is True and bl["percent"] == 40 and bl["override"] is True
            diag = client.get("/api/screen/diag")
            assert diag["direct_fb"] is True and diag["backlight_override"] is True
            assert diag["backlight_percent"] == 40 and diag["overflow_count"] == 0
            st_bl = client.get("/api/status")["device"]["backlight"]
            assert st_bl == {"percent": 40, "override": True, "stock_percent": 50}

            # Turning back to a stock page auto-restores stock brightness in firmware and mirrors in service state.
            engine._on_visibility(SimpleNamespace(visible=False, reason="stock_page"))
            st_after = client.get("/api/status")["device"]["backlight"]
            assert st_after == {"percent": 50, "override": False, "stock_percent": 50}
            engine.visible = True
            client.put("/api/screen/backlight", {"percent": 40})

            # CLI screen backlight + diag (--json)
            monkeypatch.setattr(cli, "_client", lambda required=True: client)
            assert cli.main(["screen", "backlight", "auto", "--json"]) == 0
            out_bl = json.loads(capsys.readouterr().out)
            assert out_bl["override"] is False and out_bl["percent"] == 50

            assert cli.main(["screen", "diag", "--json"]) == 0
            out_diag = json.loads(capsys.readouterr().out)
            assert out_diag["direct_fb"] is True and out_diag["backlight_override"] is False

            # Hardware button event -> SSE 'button' + foreground action dispatch
            engine.action_router.set_foreground(
                [{"id": "primary", "label": "确认", "triggers": ["screen:primary"]}],
                control=None,
                active=True,
            )
            fake.button(3, hold=False)
            seen_types: list[str] = []
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline and "button" not in seen_types:
                try:
                    ev = ev_q.get(timeout=0.05)
                    seen_types.append(ev["type"])
                except queue.Empty:
                    pass
            assert "button" in seen_types
            engine.bus.unsubscribe(ev_q)
        finally:
            engine._screen = None
            screen.close(leave=False)
            fake.stop()
    finally:
        service.shutdown()
