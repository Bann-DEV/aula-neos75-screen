"""HID and system power lifecycle tests using in-memory devices and HTTP streams."""
from __future__ import annotations

import io
import json
import os
import queue
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import urlencode

import pytest
from PIL import Image

from neos75screen import constants as c
from neos75screen import protocol, transport
from neos75screen.errors import DeviceNotFound
from neos75screen.live import runner
from neos75screen.service import server
from neos75screen.service.engine import Engine, ServiceRunner
from neos75screen.service.paths import Settings

HELLO = protocol.build_realtime(c.RT_HELLO)


class Device:
    def __init__(self):
        self.open_path = Mock()
        self.incoming = queue.Queue()
        self.write = Mock(return_value=65)
        self.close = Mock()

    def read(self, size, timeout_ms):
        try:
            item = self.incoming.get(timeout=timeout_ms / 1000)
        except queue.Empty:
            return []
        if isinstance(item, OSError):
            raise item
        return item


@pytest.fixture(autouse=True)
def fast_hid_poll(monkeypatch):
    monkeypatch.setattr(c, "READ_POLL_MS", 5)


@pytest.fixture
def pipe():
    device = Device()
    with transport.HidapiTransport(SimpleNamespace(device=lambda: device), b"test") as hid:
        yield device, hid


@pytest.mark.parametrize("written", [-1, 0, 64, 65])
def test_write_length(pipe, written):
    device, hid = pipe
    device.write.return_value = written
    if written == 65:
        hid.write(HELLO)
    else:
        with pytest.raises(OSError, match=f"^HID short/failed write: {written}/65$"):
            hid.write(HELLO)
    device.write.assert_called_once_with(bytes([c.REPORT_ID]) + HELLO)


@pytest.mark.parametrize("disconnect", [False, True])
def test_wake_all_readers(pipe, disconnect, monkeypatch):
    device, hid = pipe
    waiting = threading.Barrier(4)
    get = hid._reports.get

    def wait_for_report(**kwargs):
        waiting.wait(timeout=2)
        return get(**kwargs)

    monkeypatch.setattr(hid._reports, "get", wait_for_report)
    with ThreadPoolExecutor(3) as pool:
        reads = [pool.submit(hid.read, 5) for _ in range(3)]
        waiting.wait(timeout=2)
        if disconnect:
            device.incoming.put(OSError("unplugged"))
        else:
            hid.close()
        assert [r.result(timeout=1) for r in reads] == [None] * 3
        assert hid.read(5) is None
        assert bool(hid.lost) == disconnect


def test_close_waits_for_write_without_blocking_acks(pipe):
    device, hid = pipe
    writing, release = threading.Event(), threading.Event()

    def write(packet):
        writing.set()
        assert release.wait(3)
        device.close.assert_not_called()
        return len(packet)

    device.write.side_effect = write
    with ThreadPoolExecutor(3) as pool:
        pending = pool.submit(hid.write, HELLO)
        try:
            assert writing.wait(1)
            device.incoming.put(HELLO)
            assert hid.read(1) == HELLO
            closing = pool.submit(hid.close)
            assert hid.read(5) is None
            assert not closing.done()
            second = pool.submit(hid.close)
        finally:
            release.set()
        pending.result(timeout=1)
        closing.result(timeout=1)
        second.result(timeout=1)
        assert not hid._reader.is_alive()
        device.close.assert_called_once()
        with pytest.raises(OSError, match="closed"):
            hid.write(HELLO)
        device.write.assert_called_once()


def test_enumerate_and_open_only_verified_paths(monkeypatch):
    paths = [b"IOService:/MiXeD/\xff:01", b"Dev/second"]
    entries = [{"path": path, "serial_number": "shared", "usage_page": c.USAGE_PAGE, "usage": c.USAGE,
                "interface_number": i} for i, path in enumerate(paths)]
    entries.extend([entries[0].copy(), {**entries[0], "path": b"other-usage", "usage": 1}])
    device = Device()
    backend = SimpleNamespace(enumerate=Mock(return_value=entries), device=Mock(return_value=device))
    monkeypatch.setattr(transport, "_hidapi", lambda: backend)
    assert transport.enumerate_screens() == [
        transport.ScreenInterface(path, "shared", c.USAGE_PAGE, c.USAGE, i) for i, path in enumerate(paths)]
    backend.enumerate.assert_called_once_with(c.VID, c.PID)
    assert transport.HidapiTransport.find_path(backend) == paths[0]
    with pytest.raises(DeviceNotFound):
        transport.open_transport(b"other-usage")
    backend.device.assert_not_called()
    for path in [None, paths[1], "Dev/second"]:
        with transport.open_transport(path):
            device.open_path.assert_called_with(paths[0] if path is None else paths[1])


def test_windows_fallback(monkeypatch):
    entry = transport.ScreenInterface(r"hid#MiXeD", None, c.USAGE_PAGE, c.USAGE, None)
    windows = SimpleNamespace(enumerate_screens=lambda: [entry], WindowsTransport=Mock())
    monkeypatch.setattr(transport, "_hidapi", lambda: None)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "neos75screen._win32", windows)
    assert transport.enumerate_screens() == [entry]
    assert transport.open_transport(entry.path) is windows.WindowsTransport.return_value
    windows.WindowsTransport.assert_called_once_with(entry.path)


def test_windows_page5_does_not_fall_back_to_shared_hid(monkeypatch, tmp_path):
    monkeypatch.setenv("NEOS75_HOME", str(tmp_path))
    entry = transport.ScreenInterface(b"verified", None, c.USAGE_PAGE, c.USAGE, None)
    windows = SimpleNamespace(WindowsTransport=Mock(side_effect=DeviceNotFound("busy")))
    shared = Mock()
    monkeypatch.setattr(transport, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setitem(sys.modules, "neos75screen._win32", windows)
    monkeypatch.setattr(transport, "_hidapi", lambda: object())
    monkeypatch.setattr(transport, "_enumerate_screens", lambda _: [entry])
    monkeypatch.setattr(transport, "HidapiTransport", shared)
    engine = Engine(Settings(run_on_start=False), fake=False, log_stdout=False)
    try:
        with pytest.raises(DeviceNotFound, match="busy"):
            engine.upload_page5_media(__file__)
        windows.WindowsTransport.assert_called_once_with("verified", exclusive=True)
        shared.assert_not_called()
        assert not engine._uploading
    finally:
        engine.close()


@pytest.fixture
def engine(monkeypatch, tmp_path):
    monkeypatch.setenv("NEOS75_HOME", str(tmp_path))
    monkeypatch.setattr("neos75screen.knobmap.PC_INPUT_SUPPORTED", False)
    e = Engine(Settings(run_on_start=False), fake=True, log_stdout=False)
    try:
        yield e
    finally:
        e.close()


def test_resume_sends_a_full_frame_again(engine, tmp_path, monkeypatch):
    provider = Mock()
    provider.start.return_value = provider
    provider.snapshot.return_value = {}
    for name in ("SystemProvider", "MediaProvider"):
        monkeypatch.setattr(runner, name, lambda: provider)
    monkeypatch.setattr(runner.render, "launch", lambda *_: pytest.fail("unexpected browser"))
    source = tmp_path / "frame.png"
    Image.new("RGB", (32, 32), "red").save(source)
    engine.set_pages(["neos_media?" + urlencode({"src": str(source), "full": 1})])
    first_baseline = {}
    show = ServiceRunner._show

    def record_show(instance, frame, shown):
        first_baseline.setdefault(instance, shown)
        return show(instance, frame, shown)

    monkeypatch.setattr(ServiceRunner, "_show", record_show)
    frames = threading.Event()
    monkeypatch.setattr(engine, "_on_update", lambda _: frames.set())
    engine.start()
    assert frames.wait(3)
    first = engine._screen
    assert engine.handle_power_event("suspend")["action"] == "stopped"
    assert first._closed and engine._screen is None
    assert engine.handle_power_event("suspend")["action"] == "ignored"
    frames.clear()
    assert engine.handle_power_event("resume")["action"] == "started"
    assert frames.wait(3)
    assert engine._screen is not first
    assert list(first_baseline.values()) == [None, None]
    assert engine._runner.frames >= 1 and engine._runner.regions == 0
    assert engine.handle_power_event("resume")["action"] == "ignored"
    assert engine.handle_power_event("suspend")["action"] == "stopped"
    engine.stop()
    assert engine.handle_power_event("resume")["action"] == "ignored"
    assert not engine._want_run


def test_flash_lock_and_power_cycles(engine, monkeypatch, tmp_path):
    waiting = threading.Event()

    def run(recovering):
        engine._set_runner("waiting")
        waiting.set()
        engine._interrupt.wait(4)

    monkeypatch.setattr(engine, "_run_loop", run)
    engine.start()
    assert waiting.wait(2)
    lock = tmp_path / "flashing.lock"
    lock.write_text(json.dumps({"pid": os.getpid()}))
    assert engine.handle_power_event("suspend")["action"] == "ignored"
    assert engine._want_run and not engine._suspended_runner
    assert "刷写" in engine.log_lines[-1]["message"]
    lock.unlink()
    assert engine.handle_power_event("suspend")["action"] == "stopped"
    lock.write_text("{}")  # even an incomplete or stale lock prevents resume
    assert engine.handle_power_event("resume")["action"] == "ignored"
    assert not engine._thread.is_alive()
    lock.unlink()
    assert engine.handle_power_event("resume")["action"] == "ignored"
    engine._last_resume -= 2  # a later wake can retry once the lock has gone
    assert engine.handle_power_event("resume")["action"] == "started"
    for _ in range(2):
        assert engine.handle_power_event("suspend")["action"] == "stopped"
        assert engine.handle_power_event("resume")["action"] == "started"


@pytest.mark.parametrize(("token", "event", "expected"),
                         [(None, "suspend", 401), ("secret", "bad", 400), ("secret", "resume", 200)])
def test_power_http_authentication_without_listener(engine, token, event, expected):
    service = object.__new__(server.Service)
    service.engine, service.token = engine, "secret"
    handler_type = server._handler(service)
    handler = object.__new__(handler_type)
    body = json.dumps({"event": event}).encode()
    handler.path = "/api/system/power" + ("?token=secret" if token is None else "")
    handler.rfile = io.BytesIO(body)
    handler.headers = {"Host": "localhost", "Content-Length": str(len(body))}
    if token:
        handler.headers["X-Neos75-Token"] = token
    handler._json = Mock()
    handler.do_POST()
    status, payload = handler._json.call_args.args
    assert status == expected
    if status == 200:
        assert payload == {"ok": True, "event": "resume", "action": "ignored"}
