"""Wired sleep: desktop executes the vendor timer while wired (service/wired_sleep.py).

No hardware: fake keyboard/screen ports and a manual clock. Mouse, lock screen, display and
media state are not inputs to the controller at all, so "they do not reset the timer" is
structural -- the tests below only ever feed Neos75 activity pulses.
"""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from fake_device import FakeVia
from neos75screen import knobpress, via
from neos75screen.service.engine import Engine
from neos75screen.service.keyboard import KeyboardControl
from neos75screen.service.paths import Settings
from neos75screen.service.standby import Standby
from neos75screen.service.wired_sleep import RETRY_S, WiredSleep

LIGHT = {"brightness": 200, "effect": 43, "speed": 131, "hue": 85, "saturation": 100}


class FakeKb:
    def __init__(self, minutes=1, connection="wired", lighting=None):
        self.minutes = minutes
        self.connection = connection
        self.lighting = dict(lighting or LIGHT)
        self.entered = 0
        self.woken = 0

    def wired_sleep_read(self):
        return {"connection": self.connection, "minutes": self.minutes, "device": "test",
                "lighting": dict(self.lighting)}

    def wired_sleep_inspect(self, record):
        return self.wired_sleep_read()

    def wired_sleep_enter(self, before_dark):
        state = self.wired_sleep_read()
        before_dark(state)  # may raise to abort, like KeyboardControl
        self.entered += 1
        self.lighting = {**self.lighting, "brightness": 0}
        return {**state, "dark": dict(self.lighting)}

    def wired_sleep_wake(self, record):
        snapshot = record["lighting"]
        self.woken += 1
        now = dict(self.lighting)
        manual = now["brightness"] != 0 or any(
            now[k] != snapshot.get(k) for k in ("effect", "speed", "hue", "saturation"))
        if manual:
            return {"restored": False, "manual": True, "lighting": now}
        self.lighting = {**now, "brightness": snapshot["brightness"]}
        return {"restored": True, "manual": False, "lighting": dict(self.lighting)}


class FakeScreen:
    def __init__(self, ok=True, reason=None):
        self.ok = ok
        self.reason = reason
        self.claims = 0
        self.releases = 0
        self.forgets = 0
        self.base = {"percent": 80, "override": False, "stock_percent": 80}

    def claim(self):
        self.claims += 1
        return {"ok": True, "base": self.base} if self.ok else {"ok": False, "reason": self.reason}

    def release(self):
        self.releases += 1

    def forget(self):
        self.forgets += 1

    def snapshot(self):
        return dict(self.base)


class Clock:
    def __init__(self, start=1000.0):
        self.now = start
        self.wall = 1_700_000_000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds
        self.wall += seconds


def make(tmp_path, kb=None, screen=None, clock=None, enabled=True, minutes=1):
    clock = clock or Clock()
    kb = kb or FakeKb(minutes=minutes)
    screen = screen or FakeScreen()
    ws = WiredSleep(kb, screen, tmp_path / "wired_sleep_recovery.json",
                    clock=clock, wall_clock=lambda: clock.wall)
    ws.set_connection("wired")
    ws.set_sensing(True)
    ws.set_screen_available(True)
    ws.set_minutes(minutes)
    ws.set_enabled(enabled)
    return ws, kb, screen, clock


def sleep_now(ws, clock, seconds=61):
    clock.advance(seconds)
    return ws.tick()


def test_timeout_sleeps_and_activity_wakes(tmp_path):
    ws, kb, screen, clock = make(tmp_path)
    assert ws.tick()["state"] == "armed"
    status = sleep_now(ws, clock)
    assert status["state"] == "sleeping" and status["keyboard_dark"] and status["screen_dark"]
    assert kb.lighting["brightness"] == 0 and screen.claims == 1
    assert (tmp_path / "wired_sleep_recovery.json").exists()
    clock.advance(30)
    ws.note_activity("keyboard")
    status = ws.tick()
    assert status["state"] == "armed"
    assert kb.lighting == LIGHT and screen.releases == 1
    assert not (tmp_path / "wired_sleep_recovery.json").exists()


def test_no_activity_means_mouse_lock_media_do_not_reset(tmp_path):
    # There is deliberately no input for mouse/lock/display/media: idle time just accumulates.
    ws, kb, screen, clock = make(tmp_path)
    for _ in range(5):
        clock.advance(10)
        assert ws.tick()["state"] == "armed"
    clock.advance(11)
    assert ws.tick()["state"] == "sleeping"


def test_sensing_unavailable_never_sleeps_and_recovery_restarts_idle(tmp_path):
    ws, kb, screen, clock = make(tmp_path)
    ws.set_sensing(False, "活动感知未授权（输入监控），不执行有线休眠")
    clock.advance(3600)
    status = ws.tick()
    assert status["state"] == "degraded" and "未授权" in status["reason"]
    assert kb.entered == 0
    ws.set_sensing(True)
    clock.advance(30)  # idle during the outage must not count
    assert ws.tick()["state"] == "armed"
    clock.advance(31)
    assert ws.tick()["state"] == "sleeping"


def test_wireless_never_sleeps_and_leaving_wired_restores(tmp_path):
    ws, kb, screen, clock = make(tmp_path)
    ws.set_connection("2.4g")
    clock.advance(3600)
    assert ws.tick()["state"] == "degraded" and kb.entered == 0
    ws.set_connection("wired")
    sleep_now(ws, clock)
    assert ws.status()["state"] == "sleeping"
    kb.connection = "2.4g"
    ws.set_connection("2.4g")
    status = ws.tick()
    assert status["state"] == "degraded"
    assert kb.lighting == LIGHT and screen.releases == 1
    assert not (tmp_path / "wired_sleep_recovery.json").exists()


def test_minutes_change_reevaluates(tmp_path):
    ws, kb, screen, clock = make(tmp_path, minutes=5)
    kb.minutes = 5
    clock.advance(90)
    assert ws.tick()["state"] == "armed"
    kb.minutes = 1
    ws.set_minutes(1)  # shortened below current idle: sleep on next tick
    assert ws.tick()["state"] == "sleeping"


def test_minutes_increased_in_hub_aborts_enter(tmp_path):
    ws, kb, screen, clock = make(tmp_path, minutes=1)
    kb.minutes = 30  # changed externally; fresh read in the enter session must abort
    clock.advance(61)
    status = ws.tick()
    assert status["state"] == "armed" and status["minutes"] == 30
    assert kb.entered == 0 and kb.lighting == LIGHT
    assert not (tmp_path / "wired_sleep_recovery.json").exists()


def test_manual_lighting_change_is_not_overwritten(tmp_path):
    ws, kb, screen, clock = make(tmp_path)
    sleep_now(ws, clock)
    kb.lighting = {**kb.lighting, "brightness": 90, "effect": 2}  # Aula Hub / Fn keys
    ws.note_activity("keyboard")
    ws.tick()
    assert kb.lighting["brightness"] == 90 and kb.lighting["effect"] == 2
    assert screen.releases == 1  # screen still restored


def test_originally_dark_stays_dark(tmp_path):
    kb = FakeKb(lighting={**LIGHT, "brightness": 0})
    ws, kb, screen, clock = make(tmp_path, kb=kb)
    sleep_now(ws, clock)
    ws.note_activity("knob")
    ws.tick()
    assert kb.lighting["brightness"] == 0


def test_disable_and_shutdown_restore(tmp_path):
    ws, kb, screen, clock = make(tmp_path)
    sleep_now(ws, clock)
    ws.set_enabled(False)
    assert ws.tick()["state"] == "disabled"
    assert kb.lighting == LIGHT
    ws.set_enabled(True)
    sleep_now(ws, clock)
    ws.shutdown()
    assert kb.lighting == LIGHT and screen.releases == 2


def test_screen_claim_failure_degrades_but_keyboard_sleeps(tmp_path):
    screen = FakeScreen(ok=False, reason="小屏未关（原厂页）")
    ws, kb, screen, clock = make(tmp_path, screen=screen)
    status = sleep_now(ws, clock)
    assert status["state"] == "sleeping" and status["keyboard_dark"] and not status["screen_dark"]
    assert status["reason"] == "小屏未关（原厂页）"
    screen.ok = True
    clock.advance(11)  # retry window
    status = ws.tick()
    assert status["screen_dark"] and status["reason"] is None


def test_unplug_while_sleeping_recovers_on_reconnect(tmp_path):
    ws, kb, screen, clock = make(tmp_path)
    sleep_now(ws, clock)
    ws.set_connection("unknown")
    status = ws.tick()
    assert status["state"] == "degraded"
    assert (tmp_path / "wired_sleep_recovery.json").exists()
    clock.advance(10)
    ws.set_connection("wired")  # back quickly: restore rather than adopt
    ws.tick()
    assert kb.lighting == LIGHT
    assert not (tmp_path / "wired_sleep_recovery.json").exists()


def test_crash_recovery_restores_on_next_start(tmp_path):
    ws, kb, screen, clock = make(tmp_path)
    sleep_now(ws, clock)
    # Simulate a crash: new controller, same recovery file, feature now off.
    ws2, kb2, screen2, _ = make(tmp_path, kb=kb, screen=FakeScreen(), clock=clock, enabled=False)
    ws2.tick()
    assert kb.lighting == LIGHT
    assert not (tmp_path / "wired_sleep_recovery.json").exists()


def test_crash_recovery_adopts_sleeping_when_still_idle(tmp_path):
    ws, kb, screen, clock = make(tmp_path)
    sleep_now(ws, clock)
    clock.advance(3600)  # service was down for an hour; keyboard still dark, untouched
    ws2, kb2, screen2, _ = make(tmp_path, kb=kb, screen=FakeScreen(), clock=clock)
    status = ws2.tick()
    assert status["state"] == "sleeping" and status["screen_dark"]
    assert kb.lighting["brightness"] == 0
    ws2.note_activity("button")
    ws2.tick()
    assert kb.lighting == LIGHT


def test_crash_recovery_drops_snapshot_if_lighting_changed(tmp_path):
    ws, kb, screen, clock = make(tmp_path)
    sleep_now(ws, clock)
    kb.lighting = {**LIGHT, "brightness": 120}  # user turned lights back on by hand
    clock.advance(3600)
    ws2, kb2, screen2, _ = make(tmp_path, kb=kb, screen=FakeScreen(), clock=clock)
    ws2.tick()
    assert kb.lighting["brightness"] == 120
    assert not (tmp_path / "wired_sleep_recovery.json").exists()


def test_recovery_file_contents(tmp_path):
    ws, kb, screen, clock = make(tmp_path)
    sleep_now(ws, clock)
    data = json.loads((tmp_path / "wired_sleep_recovery.json").read_text(encoding="utf-8"))
    assert data["lighting"] == LIGHT and data["minutes"] == 1 and data["slept_at"] > 0


def test_status_reports_proximity_unsupported(tmp_path):
    ws, *_ = make(tmp_path)
    status = ws.status()
    assert status["proximity_wake"] == "unsupported_wired"
    assert "感应唤醒暂不支持" in status["proximity_note"]


def test_settings_default_off_and_type_checked():
    assert Settings().wired_sleep_enabled is False
    assert Settings().update({"wired_sleep_enabled": True}).wired_sleep_enabled is True
    with pytest.raises(ValueError):
        Settings().update({"wired_sleep_enabled": "yes"})


def test_wired_device_matches_only_wired_vid_pid():
    assert knobpress.wired_device_matches(r"\\?\HID#VID_1EA7&PID_4884&MI_00#7&abc")
    assert not knobpress.wired_device_matches(r"\\?\HID#VID_6D66&PID_8572&MI_00#7&abc")
    assert not knobpress.wired_device_matches(r"\\?\HID#VID_046D&PID_C52B#7&abc")


def test_keyboard_control_temporary_dark_and_wake(tmp_path):
    """KeyboardControl port against FakeVia: brightness 0 with save=False (no flash save)."""
    fake = FakeVia()
    fake.system[7] = 5
    control = KeyboardControl(tmp_path, opener=lambda: via.Keyboard(fake, None, "wired"))
    seen = {}
    result = control.wired_sleep_enter(lambda state: seen.update(state))
    assert seen["minutes"] == 5 and seen["connection"] == "wired"
    assert result["dark"]["brightness"] == 0 and fake.light["brightness"] == 0
    assert fake.saved == []  # save=False: nothing written to keyboard flash
    wake = control.wired_sleep_wake(seen)
    assert wake["restored"] and fake.light["brightness"] == 255
    assert fake.saved == []


@pytest.fixture
def display():
    engine = Engine.__new__(Engine)
    engine.log = Mock()
    engine._runner = engine.wired_sleep = None
    engine._backlight_claims = {}
    engine._backlight_base = None
    engine._backlight_lock = threading.RLock()
    engine.backlight = {"percent": 80, "override": False, "stock_percent": 80}
    engine.visible = True
    engine._screen = SimpleNamespace(capabilities=SimpleNamespace(live_backlight=True))
    writes = []

    def write(percent):
        writes.append(percent)
        engine.backlight = {"percent": 80 if percent is None else percent,
                            "override": percent is not None, "stock_percent": 80}
        return {"ok": True, **engine.backlight}

    engine._write_backlight = write
    return engine, writes


def test_backlight_arbitration_standby_and_wired_sleep(display):
    """Either owner dark keeps 0; restoring happens only after the last release."""
    engine, writes = display
    assert engine._backlight_claim("wired_sleep")["ok"]
    assert writes == [0]
    assert engine._backlight_claim("standby")["ok"]  # second claim: no extra write
    assert writes == [0]
    engine._backlight_release("wired_sleep")  # standby still wants dark
    assert writes == [0] and engine.backlight["percent"] == 0
    engine._backlight_release("standby")  # last release restores stock (None)
    assert writes == [0, None] and engine.backlight["percent"] == 80
    # Manual override forgets claims without writing.
    engine._backlight_claim("wired_sleep")
    engine._backlight_forget("wired_sleep")
    assert not engine.backlight_claimed_by("wired_sleep")


def test_activity_wakes_immediately_despite_screen_retry(tmp_path):
    screen = FakeScreen(ok=False, reason="小屏未关（实时显示未运行）")
    ws, kb, screen, clock = make(tmp_path, screen=screen)
    sleep_now(ws, clock)
    ws.note_activity("keyboard")  # same instant: screen-claim backoff must not delay wake
    assert ws.tick()["state"] == "armed"
    assert kb.lighting == LIGHT


@pytest.fixture
def keyboard(tmp_path):
    device = FakeVia()
    device.system[7] = 1
    engine = Engine.__new__(Engine)
    engine.kb = KeyboardControl(tmp_path, opener=lambda: via.Keyboard(device, None, "wired", "A"))
    engine.wired_sleep, _, _, clock = make(tmp_path, kb=engine.kb)
    sleep_now(engine.wired_sleep, clock)
    assert device.light["brightness"] == 0
    return engine, device, clock


@pytest.mark.parametrize("change, expected", [({"effect": 2}, 255), ({"hue": 80}, 255),
                                               ({"brightness": 0}, 0), ({"brightness": 111}, 111)])
def test_manual_light_edit_saves_real_brightness(keyboard, change, expected):
    engine, device, _ = keyboard
    saved = []
    device.save_custom_menu = lambda channel: saved.append(device.light["brightness"])
    engine.kb.state()
    backup = json.loads(engine.kb.backup_path.read_text(encoding="utf-8"))
    assert backup["lighting"]["brightness"] == 255
    engine.set_keyboard_lighting(change)
    engine.wired_sleep.note_activity()
    engine.wired_sleep.tick()
    assert saved == [expected] and device.light["brightness"] == expected


def test_failed_edit_and_restore_keep_journal(keyboard):
    engine, device, _ = keyboard
    with pytest.raises(ValueError):
        engine.set_keyboard_lighting({"effect": 255})
    engine.kb.restore = Mock(side_effect=via.ViaError("busy"))
    with pytest.raises(via.ViaError):
        engine.restore_keyboard_backup()
    engine.wired_sleep.note_activity()
    engine.wired_sleep.tick()
    assert device.light["brightness"] == 255


@pytest.mark.parametrize("restart", [False, True])
def test_recovery_rejects_other_keyboard(keyboard, tmp_path, restart):
    engine, original, clock = keyboard
    ws = engine.wired_sleep
    ws.set_connection("unknown")
    ws.tick()
    other = FakeVia()
    other.light["brightness"] = 0
    engine.kb._opener = lambda: via.Keyboard(other, None, "wired", "B")
    if restart:
        clock.advance(120)
        ws, *_ = make(tmp_path, kb=engine.kb, clock=clock)
    ws.set_connection("wired")
    assert ws.tick()["state"] == "degraded"
    assert other.light["brightness"] == 0 and ws._recovery_path.exists()
    engine.kb._opener = lambda: via.Keyboard(original, None, "wired", "A")
    clock.advance(RETRY_S + 1)
    ws.tick()
    assert original.light["brightness"] == 255 and not ws._recovery_path.exists()


@pytest.mark.parametrize("during_read", [True, False])
def test_activity_racing_enter_wins(tmp_path, during_read):
    ws, kb, screen, clock = make(tmp_path)
    enter = kb.wired_sleep_enter

    def interrupt(before_dark):
        if during_read:
            ws.note_activity()
        result = enter(before_dark)
        ws.note_activity()
        return result

    kb.wired_sleep_enter = interrupt
    assert sleep_now(ws, clock)["state"] == "armed"
    assert kb.lighting == LIGHT and not screen.claims
    assert kb.entered == (0 if during_read else 1)


def test_sensing_lost_while_asleep_restores_and_disarms(tmp_path):
    ws, kb, screen, clock = make(tmp_path)
    sleep_now(ws, clock)
    ws.set_sensing(False, "listener stopped")
    assert ws.tick()["state"] == "degraded"
    assert kb.lighting == LIGHT and screen.releases == 1
    clock.advance(120)
    ws.set_sensing(True)
    assert ws.tick()["remaining_seconds"] == 60


def test_journal_failure_prevents_dimming(tmp_path):
    ws, kb, _, clock = make(tmp_path)
    ws._recovery_path.mkdir()
    assert sleep_now(ws, clock)["state"] == "degraded"
    assert not kb.entered and kb.lighting == LIGHT


def test_recovery_probes_even_when_disabled_without_screen(tmp_path):
    ws, kb, screen, clock = make(tmp_path)
    sleep_now(ws, clock)
    engine = Engine.__new__(Engine)
    engine.wired_sleep = WiredSleep(kb, screen, ws._recovery_path, clock=clock)
    engine.fake, engine.kb, engine._screen = False, kb, None
    engine._kb_probe, engine._kb_probe_at, engine._kb_probing = {}, float("-inf"), False
    engine.keyboard, engine.knobs = {"reported": False}, SimpleNamespace(pc_input=False)
    done = threading.Event()
    engine.wired_sleep.set_minutes = lambda _: done.set()
    engine._sync_wired_sleep_inputs()
    assert done.wait(2)
    engine._sync_wired_sleep_inputs()
    assert engine.wired_sleep.tick()["state"] == "disabled"
    assert kb.lighting == LIGHT and not engine.wired_sleep.needs_probe


def test_recovery_retries_without_activity_and_does_not_redarken(tmp_path):
    ws, kb, _, clock = make(tmp_path)
    sleep_now(ws, clock)
    ws, _, screen, _ = make(tmp_path, kb=kb, clock=clock)
    wake = kb.wired_sleep_wake
    kb.wired_sleep_wake = Mock(side_effect=TimeoutError())
    assert ws.tick()["state"] == "degraded"
    kb.wired_sleep_wake = wake
    clock.advance(RETRY_S + 1)
    assert ws.tick()["state"] == "armed"
    assert kb.lighting == LIGHT and not screen.claims


def test_independent_retry_deadlines_and_bluetooth(tmp_path):
    ws, kb, _, clock = make(tmp_path)
    enter = kb.wired_sleep_enter
    kb.wired_sleep_enter = Mock(side_effect=TimeoutError())
    sleep_now(ws, clock)
    for _ in range(4):
        clock.advance(1)
        ws.set_screen_available(True)
        ws.tick()
    kb.wired_sleep_enter.assert_called_once()
    kb.wired_sleep_enter = enter
    clock.advance(RETRY_S)
    assert ws.tick()["state"] == "sleeping"
    ws.set_connection("bluetooth")
    for _ in range(4):
        clock.advance(1)
        ws.tick()
    assert not kb.woken
    ws.set_connection("wired")
    ws.tick()
    assert kb.lighting == LIGHT


def test_backlight_release_and_manual_failure_retain_standby_claim(display):
    engine, writes = display
    standby = Standby(engine, SimpleNamespace(screen=engine._screen))
    standby._light(True)
    write = engine._write_backlight
    engine._write_backlight = Mock(side_effect=TimeoutError())
    with pytest.raises(TimeoutError):
        engine.set_screen_backlight(50)
    standby._light(False)
    assert engine.backlight_claimed_by("standby") and "brightness" in standby.errors
    engine._write_backlight = write
    standby._light(False)
    assert writes == [0, None] and not standby.errors


def test_retry_screen_without_second_keyboard_write(tmp_path):
    ws, kb, screen, clock = make(tmp_path)
    sleep_now(ws, clock)
    screen.release = Mock(side_effect=[TimeoutError(), None])
    ws.note_activity()
    status = ws.tick()
    assert status["screen_dark"] and not status["keyboard_dark"]
    clock.advance(RETRY_S + 1)
    assert ws.tick()["state"] == "armed"
    assert screen.release.call_count == 2 and kb.woken == 1


@pytest.mark.parametrize("mono_delta, activity", [(0, False), (35, False), (35, True), (0, True)])
def test_resume_only_compensates_missing_idle(tmp_path, mono_delta, activity):
    ws, _, _, clock = make(tmp_path)
    stamp = ws.suspend_stamp()
    clock.wall += 35
    clock.now += mono_delta
    if activity:
        ws.note_activity()
    ws.resume(stamp)
    assert ws.tick()["idle_seconds"] == (0 if activity else 35)


def test_disabled_timer_does_not_broadcast_every_second(tmp_path):
    ws, _, _, clock = make(tmp_path, enabled=False)
    ws._on_status = Mock()
    for _ in range(5):
        clock.advance(1)
        ws.tick()
    ws._on_status.assert_called_once()
