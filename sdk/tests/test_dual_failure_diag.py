"""Dual-HID first-failure diagnostics with both lanes and all control traffic in memory."""
import json
import struct
import time

import pytest

from conftest import gradient
from fake_device import FakeScreen
from neos75screen import Screen, Timeouts, constants as c, protocol as p
from neos75screen.errors import ProtocolError
from neos75screen.live.runner import _frame_error
from neos75screen.transport import MockTransport


@pytest.fixture(autouse=True)
def windows_policy(monkeypatch):
    # These failure stages use the concurrent split and simulated WinError 31.
    monkeypatch.setattr("neos75screen.screen.platform", "win32")


def _show(screen):
    # 4233 stream bytes split into two Features and four Side packets.
    return screen.show_rgb565(bytes(32 * 66 * 2), width=32, height=66)


class _FaultTransport(MockTransport):
    """Fail one specific write or reply, then optionally fail BA and LEAVE as well."""

    def __init__(self, fault, *, reader_lost=False, fail_leave=False):
        self.fake = FakeScreen(profile="v6")
        super().__init__(self.fake)
        self.fake.attach(self)
        self.fault = fault
        self.reader_lost = reader_lost
        self.fail_leave = fail_leave
        self.first = OSError("[WinError 31] A device attached to the system is not functioning.")
        self.first.winerror = 31
        self.ba_error = OSError("HID write failed")
        self.leave_error = OSError("LEAVE failed")
        self.drop_first_ack = False
        self.steps = []

    def _close_device(self):
        self.fake.stop()

    def supports_dual_hid(self):
        return True

    def _fail(self, stage):
        if stage == self.fault:
            self.steps.append(stage)
            if self.reader_lost:
                self.disconnect()
            raise self.first

    def _write_feature(self, report):
        if struct.unpack_from("<I", report, 8)[0] == 1:
            self._fail("EP0")

    def _write_report(self, report):
        if report[0] == c.BA and self.ba_error is not None:
            self.steps.append("BA")
            if self.drop_first_ack:
                self.drop_first_ack = False
                return
            raise self.ba_error
        sub = report[5] if report[0] == c.A5 else None
        if sub == c.RT_ENTER:
            self._fail("enter")
        if sub == c.RT_DUAL_START:
            self._fail("start")
            if self.fault == "reject":
                self.inject(p.build_realtime(sub, b"\x03" + report[10:14]))
                return
            self.inject(p.build_realtime(sub, b"\0" + report[10:14]))
        elif sub == c.RT_DUAL_SIDE:
            self._fail("first_side")
            if struct.unpack_from("<H", report, 10)[0] == 1:
                self._fail("EP2")
        elif sub == c.RT_DUAL_COMMIT:
            self._fail("commit")
            status = 3 if self.fault == "bad_crc" else c.FRAME_SHOWN
            self.inject(p.build_realtime(c.RT_EVENT_FRAME_DONE, struct.pack("<BHH", status, 1, 0) + report[6:10]))
        elif sub == c.RT_DUAL_ABORT:
            self.abort_ns = time.time_ns()
            self.steps.append("ABORT")
            raise OSError("ABORT failed")
        else:
            if sub == c.RT_LEAVE:
                self.steps.append("LEAVE")
                if self.fail_leave:
                    raise self.leave_error
            super()._write_report(report)


@pytest.mark.parametrize("fault,stage", [
    ("EP0", "EP0 Feature 2/2"), ("EP2", "EP2 Side 2/4"),
    ("start", "EP2 START"), ("commit", "EP2 COMMIT"),
])
@pytest.mark.parametrize("fail_leave", [False, True])
def test_first_write_survives_abort_ba_and_leave_errors(caplog, fault, stage, fail_leave):
    t = _FaultTransport(fault, fail_leave=fail_leave)
    started_ns = time.time_ns()
    with pytest.raises(OSError) as caught:
        with Screen.open(t, keepalive=False) as screen:
            _show(screen)

    assert t.steps == [fault, "ABORT", "BA", "LEAVE"]
    assert t.lost is None and not screen.dual_hid_active
    assert caught.value is (t.leave_error if fail_leave else t.ba_error)
    if fail_leave:
        assert t.leave_error.__context__ is t.ba_error
    assert t.ba_error.__cause__ is t.first
    assert _frame_error(t.ba_error) == f"{stage}: {t.first} → BA: {t.ba_error}"
    assert t.first.dual_hid_stage == stage and t.first.winerror == 31
    assert started_ns <= t.first.dual_hid_failed_at_ns <= t.abort_ns
    assert stage in screen.dual_hid_error and str(t.first) in screen.dual_hid_error
    assert any(screen.dual_hid_error in message for message in caplog.messages)


@pytest.mark.parametrize("lane,stage", [("EP0", "EP0 Feature 2/2"), ("EP2", "EP2 Side 2/4")])
def test_disconnect_already_observed_preserves_original_write_error(lane, stage):
    t = _FaultTransport(lane, reader_lost=True)
    with pytest.raises(OSError) as caught:
        with Screen.open(t, keepalive=False) as screen:
            _show(screen)
    assert t.steps == [lane] and t.lost is not None
    assert caught.value is t.first and caught.value.winerror == 31
    assert caught.value.dual_hid_stage == stage
    assert caught.value.dual_hid_failed_at_ns > 0
    assert screen.dual_hid_error == _frame_error(caught.value)


def test_enter_loss_is_distinct_from_first_frame_failure():
    t = _FaultTransport("enter")
    with pytest.raises(OSError) as caught:
        with Screen.open(t, keepalive=False) as screen:
            _show(screen)
    assert _frame_error(caught.value) == f"ENTER: {t.first}"
    assert screen.dual_hid_error is None and t.steps == ["enter"]


@pytest.mark.parametrize("fault,stage", [("reject", "START reply"), ("bad_crc", "FRAME_DONE reply")])
def test_reply_failure_distinct_from_control_write(fault, stage):
    t = _FaultTransport(fault)
    with pytest.raises(OSError) as caught:
        with Screen.open(t, keepalive=False) as screen:
            _show(screen)
    first = caught.value.__cause__
    assert isinstance(first, ProtocolError) and first.dual_hid_stage == stage
    assert first.dual_hid_failed_at_ns > 0
    assert stage in screen.dual_hid_error
    assert ("ABORT" in t.steps) == (fault == "reject")


def test_same_frame_ba_ack_retry_keeps_the_first_write_error():
    t = _FaultTransport("EP2")
    t.drop_first_ack = True
    with pytest.raises(OSError) as caught:
        with Screen.open(t, timeouts=Timeouts(ack=0.02), keepalive=False) as screen:
            _show(screen)
    assert t.steps == ["EP2", "ABORT", "BA", "BA", "LEAVE"]
    assert caught.value is t.ba_error and t.ba_error.__cause__ is t.first


def test_stream_without_show_frame_retry_preserves_ba_cause():
    t = _FaultTransport("start")
    with pytest.raises(OSError) as caught:
        with Screen.open(t, keepalive=False) as screen:
            screen.stream([gradient()])
    assert caught.value is t.ba_error and t.ba_error.__cause__ is t.first
    assert t.first.dual_hid_stage == "EP2 START"


def test_successful_replay_does_not_chain_first_error_to_later_frame():
    t = _FaultTransport("EP0")
    t.ba_error = None
    with Screen.open(t, keepalive=False) as screen:
        assert _show(screen).shown and not screen.dual_hid_active
        assert "EP0 Feature 2/2" in screen.dual_hid_error
        t.ba_error = OSError("next frame failed")
        with pytest.raises(OSError) as caught:
            _show(screen)
        assert caught.value is t.ba_error and caught.value.__cause__ is None


@pytest.mark.parametrize("fault,stage", [("EP0", "EP0 Feature 2/3"), ("first_side", "EP2 Side 1/1")])
def test_serialized_write_failure_aborts_and_replays_once(monkeypatch, fault, stage):
    import fake_device

    monkeypatch.setattr(fake_device, "BUILD", "V1.0.3 Sep  6 2026 20:47:09")
    t = _FaultTransport(fault)
    t.ba_error = None
    with Screen.open(t, keepalive=False) as screen:
        assert screen.dual_hid_active and screen.dual_hid_serialized
        assert _show(screen).shown and _show(screen).shown
        assert not screen.dual_hid_active and t.first.dual_hid_stage == stage
        assert t.steps == [fault, "ABORT"] and t.fake.frames_ok == 2
        assert screen.display_trace()["first_error"]["winerror"] == 31


@pytest.mark.parametrize("build,serial,stage", [
    ("V1.0.3 Sep  6 2026 20:47:09", True, "EP0 Feature 2/3"),
    ("V1.0.3 Sep  6 2026 23:18:16", False, "EP0 Feature 2/2"),
])
def test_feature_loss_reconnect_and_runner_restart_keep_fallback_for_same_build(tmp_path, monkeypatch, build, serial, stage):
    import fake_device
    from neos75screen.errors import DeviceLost
    from neos75screen.service import engine as service
    from neos75screen.service.paths import Settings

    monkeypatch.setenv("NEOS75_HOME", str(tmp_path))
    monkeypatch.setattr(fake_device, "BUILD", build)
    monkeypatch.setattr(service, "RETRY_S", 0.01)
    engine = service.Engine(Settings(run_on_start=False), fake=True, config=tmp_path / "pages.json", log_stdout=False)
    attempts = []
    errors = []

    def open_screen():
        t = _FaultTransport("EP0" if not attempts else None, reader_lost=True)
        t.ba_error = None
        return Screen.open(t, keepalive=False)

    def run(runner, seconds):
        screen = runner.screen
        mode = engine.status()["device"]["dual_hid"]
        attempts.append((mode["active"], mode["serialized"]))
        if len(attempts) == 1:
            try:
                _show(screen)
            except OSError as exc:
                errors.append((exc.winerror, exc.dual_hid_stage))
                raise DeviceLost(screen.lost) from exc
        elif len(attempts) in (2, 3):
            assert _show(screen).shown
        raise service._Stop

    monkeypatch.setattr(engine, "_open_screen", open_screen)
    monkeypatch.setattr(service.ServiceRunner, "run", run)
    monkeypatch.setattr(engine.knobs, "screen_session", lambda: None)
    try:
        engine._want_run = True
        engine._run_loop()
        assert errors == [(31, stage)]
        fallback = (not serial, True)  # concurrent -> serialized, serialized -> BA
        assert attempts == [(True, serial), fallback]
        for banner in (" ".join(build.split()), "V1.0.3 Nov 11 2026 00:21:02"):
            monkeypatch.setattr(fake_device, "BUILD", banner)
            engine._run_loop()
        assert attempts == [(True, serial), fallback, fallback, (True, False)]
        history = [json.loads(row) for row in (tmp_path / "screen-history.jsonl").read_text().splitlines()]
        assert next(row for row in history if row["event"] == "lost")["trace"]["first_error"]["winerror"] == 31
        closed = [row["trace"] for row in history if row["event"] == "closed"]
        assert len(closed) == 3
        for trace in closed[:2]:
            assert trace["channel"] == ("ba" if serial else "dual")
            assert trace["confirmed"] == 1 and trace["first_error"] is None
    finally:
        engine.close()
    if not serial:
        # A new service remembers failed concurrent transfers for this build only.
        monkeypatch.setattr(fake_device, "BUILD", build)
        engine = service.Engine(Settings(run_on_start=False), fake=True, config=tmp_path / "pages.json", log_stdout=False)
        monkeypatch.setattr(engine, "_open_screen", open_screen)
        monkeypatch.setattr(engine.knobs, "screen_session", lambda: None)
        try:
            engine._want_run = True
            for mode, expected in (("auto", (True, True)), ("concurrent", (True, False)),
                                   ("standard", (False, False)), ("serial", (True, True))):
                engine.settings.transfer_mode = mode
                engine._run_loop()
                assert attempts[-1] == expected
            monkeypatch.setattr(fake_device, "BUILD", "V1.0.3 Sep  6 2026 20:47:09")
            engine.settings.transfer_mode = "concurrent"
            engine._run_loop()
            assert attempts[-1] == (True, True)  # incompatible firmware remains serialized
        finally:
            engine.close()
