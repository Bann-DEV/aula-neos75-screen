"""Dual-HID first-failure diagnostics with both lanes and all control traffic in memory."""
import struct
import time

import pytest

from conftest import gradient
from fake_device import FakeScreen
from neos75screen import Screen, Timeouts, constants as c, protocol as p
from neos75screen.errors import ProtocolError
from neos75screen.live.runner import _frame_error
from neos75screen.transport import MockTransport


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
            if struct.unpack_from("<H", report, 10)[0] == 1:
                self._fail("EP2")
        elif sub == c.RT_DUAL_COMMIT:
            self._fail("commit")
            self.inject(p.build_realtime(c.RT_EVENT_FRAME_DONE, struct.pack("<BHH", 3, 1, 0) + report[6:10]))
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
