"""P3-B contracts, using JSONL pipe peers and the protocol-level fake keyboard only."""
from __future__ import annotations

import copy
import json
import queue
import re
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock

import pytest

from fake_device import FakeVia
from neos75screen import knob_mac, knobmap, via
from neos75screen.service.engine import Engine
from neos75screen.service.keyboard import KeyboardControl
from neos75screen.service.paths import Settings
from neos75screen.service.server import ApiError, Service


@pytest.mark.parametrize(("text", "tokens"), [
    ("Cmd+Shift+T", ("cmd", "shift", "t")), ("Opt+Left", ("alt", "left")), ("Ctrl++", ("ctrl", "=")),
    ("option+command+F24", ("alt", "cmd", "f24")), ("Super+PgDn", ("cmd", "pagedown")), ("Ctrl+T", ("ctrl", "t")),
])
def test_shortcuts(text, tokens):
    assert knobmap.parse_key_tokens(text) == tokens
    assert knobmap.validate({"volume": {"cw": {"action": "keys", "keys": text}}})["volume"]["cw"]["keys"] == text


@pytest.mark.parametrize(("platform", "ready"), [("darwin", True), ("darwin", False), ("win32", True), ("linux", False)])
def test_platform_capabilities(monkeypatch, platform, ready):
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(knob_mac, "helper_path", lambda: "fake" if ready else None)
    caps = knobmap.platform_capabilities()
    assert caps["platform"] == platform
    assert caps["screen_turn"] == (platform != "linux")
    for k in ("screen_press", "volume_turns", "volume_press", "post_shortcut", "suppress_media", "helper_ready"):
        assert caps[k] is ready
    assert caps["via_enhanced"] is False
    assert knobmap.platform_capabilities({"active": False})["via_enhanced"] is False
    assert knobmap.platform_capabilities({"active": True})["via_enhanced"] is True
    zoom = next(a for a in knobmap.catalog()["actions"] if a["id"] == "zoom_in")
    assert zoom["label"] == ("放大（⌘ + =）" if platform == "darwin" else "放大（Ctrl + 滚轮）")
    assert "suppress_media" not in knobmap.validate({"suppress_media": False})
    with pytest.raises(ValueError):
        knobmap.validate({"suppress_media": 1})


def pipe_peer(script):
    return subprocess.Popen([sys.executable, "-u", "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            text=True, encoding="utf-8", bufsize=1)


READY = {"type": "ready", "hid": True, "tap": True, "permissions": {"input_monitoring": True, "accessibility": True}}


def stream(rows, wait=True):
    lines = "\n".join(json.dumps(row) for row in rows)
    return pipe_peer(f"import sys\nprint({lines!r})\n" + ("sys.stdin.read()" if wait else ""))


def test_wired_activity_only_delivers_keyless_pulses(monkeypatch):
    proc = stream([READY, {"type": "activity"}])
    worker = Mock(return_value=proc)
    monkeypatch.setattr(knob_mac, "_worker", worker)
    calls = queue.Queue()
    hook = knob_mac.MacKnobInputHook(Mock(), screen_press=False, activity=True,
                                     on_activity=lambda *args: calls.put(args))
    try:
        hook.start()
        assert "--activity" in worker.call_args.args
        assert calls.get(timeout=2) == ()
    finally:
        hook.stop()


def test_hook_json_lines_and_clean_stop(monkeypatch):
    proc = stream([READY, {"type": "event", "source": "via_key", "knob": "volume", "value": -1},
                   {"type": "event", "source": "hid", "knob": "screen", "value": 2}])
    worker = Mock(return_value=proc)
    monkeypatch.setattr(knob_mac, "_worker", worker)
    events, errors = queue.Queue(), Mock()
    hook = knob_mac.MacKnobInputHook(lambda k, v: events.put((k, v)), on_error=errors, volume_turns=True,
                                     releases=True, via_keys={"cw": "f13", "ccw": "f14"}, suppress_media=True)
    try:
        hook.start()
        assert hook.ready == READY
        assert [events.get(timeout=2), events.get(timeout=2)] == [("volume", -1), ("screen", 2)]
        args = worker.call_args.args
        assert args[0] == "knob-listen" and "--suppress-media" in args and "--screen-press" in args
        assert "--volume-turns" not in args and args[-2:] == ("--via-map", "cw:f13,ccw:f14")
    finally:
        hook.stop()
        hook.stop()
    errors.assert_not_called()
    assert proc.returncode == 0 and proc.stdin.closed and proc.stdout.closed


@pytest.mark.parametrize("denied", [True, False])
def test_hook_fault(monkeypatch, denied):
    rows = [{"type": "error", "code": "permission_denied", "message": "需要输入监控"}] if denied else [READY]
    proc = stream(rows, wait=False)
    monkeypatch.setattr(knob_mac, "_worker", lambda *args: proc)
    errors = queue.Queue()
    hook = knob_mac.MacKnobInputHook(Mock(), on_error=lambda c, m: errors.put((c, m)))
    try:
        if denied:
            with pytest.raises(knob_mac.KnobError, match="需要输入监控"):
                hook.start()
        else:
            hook.start()
        code, message = errors.get(timeout=2)
        assert code == ("permission_denied" if denied else "helper_exited") and message
    finally:
        hook.stop()


def test_sender_protocol_permission_and_restart(monkeypatch, tmp_path):
    log = tmp_path / "requests"
    script = f"""
import json, sys
for line in sys.stdin:
    with open({str(log)!r}, 'a') as out:
        out.write(line)
    denied = json.loads(line).get('name') == 'mute'
    print(json.dumps(dict(ok=False, code='permission_denied', error='denied') if denied else dict(ok=True)))
"""
    processes = []

    def worker(cmd):
        assert cmd == "action-send"
        processes.append(pipe_peer(script))
        return processes[-1]

    monkeypatch.setattr(knob_mac, "_worker", worker)
    if sys.platform == "win32":  # WinSock select only accepts sockets; these are fake macOS pipes.
        monkeypatch.setattr(knob_mac.select, "select", lambda r, w, x, timeout: (r, [], []))
    sender = knob_mac.MacInputSender()
    try:
        sender.keys(knobmap.parse_keys("Cmd+Shift+T"))
        sender.keys(("ctrl", "left"))
        sender.media("media_next")
        sender.wheel(-1, horizontal=True)
        sender.wheel(1, ctrl=True)
        sender.calculator()
        sender.run("~/Music")
        with pytest.raises(knob_mac.KnobError) as exc:
            sender.media("mute")
        assert exc.value.code == "permission_denied"
        assert len(processes) == 1
        processes[0].kill()
        processes[0].wait()
        sender.media("play_pause")
        assert len(processes) == 2
    finally:
        sender.close()
    assert [json.loads(line) for line in log.read_text().splitlines()] == [
        {"op": "keys", "keys": ["cmd", "shift", "t"]}, {"op": "keys", "keys": ["ctrl", "left"]},
        {"op": "media", "name": "media_next"}, {"op": "wheel", "notches": -1, "horizontal": True, "zoom": False},
        {"op": "wheel", "notches": 1, "horizontal": False, "zoom": True}, {"op": "calculator"},
        {"op": "open", "target": "~/Music"}, {"op": "media", "name": "mute"}, {"op": "media", "name": "play_pause"}]
    assert all(p.poll() is not None for p in processes)


def test_sender_fallback(monkeypatch):
    monkeypatch.setattr(knob_mac, "helper_path", lambda: None)
    opened = Mock()
    monkeypatch.setattr(subprocess, "run", opened)
    sender = knob_mac.MacInputSender()
    sender.run("https://example.com/?a=1&b=2")
    sender.calculator()
    assert [c.args[0] for c in opened.call_args_list] == [
        ["/usr/bin/open", "https://example.com/?a=1&b=2"], ["/usr/bin/open", "/System/Applications/Calculator.app"]]
    with pytest.raises(FileNotFoundError):
        sender.keys(("cmd", "t"))


def test_mapper_error_keeps_firmware_turns(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(knobmap, "PC_INPUT_SUPPORTED", True)
    monkeypatch.setattr(knob_mac, "_worker", lambda *args: stream([
        {"type": "error", "code": "permission_denied", "message": "需要输入监控"}], wait=False))
    steps = queue.Queue()
    mapper = knobmap.KnobMapper(step_page=steps.put)
    mapper.start()
    try:
        mapper.configure({"screen": {"cw": "page_prev", "press": "mute"}})
        status = mapper.status()
        assert status["hook_error_code"] == "permission_denied" and not status["hook"]
        assert status["hook_error"] == "需要输入监控" and status["takeover"] and mapper.machine.config["enabled"]
        mapper.screen_turn(1)
        assert steps.get(timeout=2) == -1
    finally:
        mapper.stop()


def test_mapper_runtime_error_reset_and_reconfigure(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    hooks, takeovers = [], queue.Queue()

    class Hook:
        def __init__(self, event, on_error, **options):
            self.emit, self.fail, self.options = event, on_error, options
            self.stop = Mock()
            hooks.append(self)

        def start(self):
            pass

    sender = Mock()
    mapper = knobmap.KnobMapper(sender=sender, hook_factory=Hook, set_takeover=takeovers.put)
    mapper.start()
    try:
        mapper.configure({"screen": {"hold_cw": "none"}})
        assert takeovers.get(timeout=2) is False
        for reset in (mapper.reset_state, lambda: hooks[0].fail("permission_denied", "权限被撤回")):
            hooks[0].emit("screen", 0)
            assert takeovers.get(timeout=2) is True
            mapper.screen_turn(1)
            reset()
            assert takeovers.get(timeout=2) is False
            assert not any(mapper.machine.held.values()) and not any(mapper.machine.turned_while_held.values())
        assert mapper.status()["hook_error_code"] == "permission_denied"
        mapper.set_via_enhanced({"cw": "f13", "ccw": "f14"})
        assert hooks[-1].options["via_keys"] == mapper.status()["via_enhanced_keys"]
        mapper.set_via_enhanced(None)
        assert hooks[-1].options["via_keys"] == {} and mapper.status()["hook_error"] is None
    finally:
        mapper.stop()
    sender.close.assert_called_once()


@pytest.fixture
def keyboard(tmp_path):
    fake = FakeVia()
    control = KeyboardControl(tmp_path, simulated=True, opener=lambda: via.Keyboard(fake))
    return fake, control


@pytest.mark.parametrize("press", [False, True])
def test_via_enable_idempotent_restore(keyboard, press, monkeypatch):
    fake, kb = keyboard
    before = copy.deepcopy(vars(fake))
    write = Mock(wraps=fake.set_encoder_value)
    monkeypatch.setattr(fake, "set_encoder_value", write)
    status = kb.enable_knob_enhance(layer=1, include_press=press)
    assert kb.backup_path.exists() and kb.knob_enhance_path.exists()
    assert status["active"] and status["layer"] == 1 and status["include_press"] is press and status["simulated"]
    assert status["via_keys"] == {"cw": "f13", "ccw": "f14", **({"press": "f15"} if press else {})}
    live = kb.knob_enhance_status(live=True)
    assert all(s["matches_sentinel"] and not s["conflict"] for s in live["slots"])
    assert [(s["sentinel"], s["current_desc"]["label"]) for s in live["slots"]] == [
        (0x68, "F13"), (0x69, "F14"), *([(0x6A, "F15")] if press else [])]
    expected = copy.deepcopy(before)
    expected["enc"][1][0] = [0x69, 0x68]
    if press:
        expected["keymap"][1][6][8] = 0x6A
    for name in ("enc", "keymap", "light", "system", "macro", "td", "saved"):
        assert getattr(fake, name) == expected[name]
    assert kb.enable_knob_enhance(layer=1, include_press=press)["created_at"] == live["created_at"]
    with pytest.raises(ValueError, match="还原"):
        kb.enable_knob_enhance(layer=0)
    assert write.call_count == 2
    restored = kb.restore_knob_enhance()
    assert not restored["active"] and not restored["conflicts"] and not kb.knob_enhance_path.exists()
    assert fake.enc == before["enc"] and fake.keymap == before["keymap"]
    assert kb.restore_knob_enhance() == restored


def test_via_conflict_preserves_edit_across_restart(keyboard):
    fake, kb = keyboard
    original = copy.deepcopy(fake.enc)
    kb.enable_knob_enhance(include_press=True)
    fake.set_encoder_value(0, 0, True, 0x04)
    kb = KeyboardControl(kb.backup_path.parent, opener=lambda: via.Keyboard(fake))
    assert kb.knob_enhance_status(live=True)["slots"][0]["conflict"]
    result = kb.restore_knob_enhance()
    assert result["conflicts"] == ["cw"] and result["status"] == "conflict" and result["via_keys"] == {}
    assert [s["slot"] for s in result["slots"]] == ["cw"] and fake.enc[0][0] == [original[0][0][0], 0x04]
    assert kb.restore_knob_enhance(force=True)["slots"] == [] and fake.enc == original


@pytest.mark.parametrize("uncertain", [True, False])
def test_partial_write_rollback(keyboard, monkeypatch, uncertain):
    fake, kb = keyboard
    original, write = copy.deepcopy(fake.enc), fake.set_encoder_value

    def fail(layer, index, cw, value):
        if value == 0x69:
            if uncertain:
                write(layer, index, cw, value)
            raise OSError("missing acknowledgement")
        write(layer, index, cw, value)

    monkeypatch.setattr(fake, "set_encoder_value", fail)
    with pytest.raises((OSError, via.ViaError)):
        kb.enable_knob_enhance()
    assert fake.enc == original and not kb.knob_enhance_path.exists()


def test_rollback_failure_leaves_retryable_journal(keyboard, monkeypatch):
    fake, kb = keyboard
    original, write = copy.deepcopy(fake.enc), fake.set_encoder_value

    def disconnected(layer, index, cw, value):
        if value != 0x68:
            raise OSError("device disconnected")
        write(layer, index, cw, value)

    monkeypatch.setattr(fake, "set_encoder_value", disconnected)
    with pytest.raises(via.ViaError):
        kb.enable_knob_enhance()
    assert kb.knob_enhance_status()["status"] == "pending"
    assert [s["slot"] for s in kb.knob_enhance_status()["slots"]] == ["cw"]
    monkeypatch.setattr(fake, "set_encoder_value", write)
    kb.restore_knob_enhance()
    assert fake.enc == original


def test_forbidden_original_or_invalid_layer_never_written(keyboard):
    fake, kb = keyboard
    fake.keymap[0][6][8] = 0x7E22
    original = copy.deepcopy(fake.enc)
    for opts in ({"include_press": True}, {"layer": -1}, {"layer": 3}, {"layer": True}):
        with pytest.raises(ValueError):
            kb.enable_knob_enhance(**opts)
    assert fake.enc == original and fake.keymap[0][6][8] == 0x7E22 and not kb.knob_enhance_path.exists()


def test_engine_routes_events_and_suspend(tmp_path, monkeypatch):
    monkeypatch.setenv("NEOS75_HOME", str(tmp_path))
    monkeypatch.setattr(knob_mac, "_worker", lambda *a: pytest.fail("unexpected native process"))
    engine = Engine(Settings(run_on_start=False), fake=True, log_stdout=False)
    service = Service.__new__(Service)
    service.engine = engine
    path = "/api/keyboard/via/knob-enhance"
    publish = Mock(wraps=engine.bus.publish)
    monkeypatch.setattr(engine.bus, "publish", publish)
    try:
        assert service.route("GET", path, {}, None)["status"] == "inactive"
        active = service.route("POST", path + "/enable", {}, {"include_press": True})
        assert active["via_keys"] == engine.knob_settings()["status"]["via_enhanced_keys"]
        assert service.route("GET", path, {"live": ["1"]}, None)["slots"][2]["current"] == 0x6A
        with pytest.raises(ApiError):
            service.route("POST", path + "/restore", {}, {"force": "false"})
        restored = service.route("POST", path + "/restore", {}, {})
        assert not restored["active"] and not engine.knob_settings()["status"]["via_enhanced"]["active"]
        events = [c.args[1]["via_enhanced"]["active"] for c in publish.call_args_list if c.args[0] == "knobs"]
        assert events[0] and not events[-1]
        reset = Mock(wraps=engine.knobs.reset_state)
        monkeypatch.setattr(engine.knobs, "reset_state", reset)
        engine.handle_power_event("suspend")
        reset.assert_called_once()
    finally:
        engine.close()


def test_adjust_enhanced_press_preserves_turn_backup(keyboard, monkeypatch):
    fake, kb = keyboard
    before = copy.deepcopy(fake.keymap)
    two = kb.enable_knob_enhance()
    write = Mock(side_effect=AssertionError("already mapped turn"))
    monkeypatch.setattr(fake, "set_encoder_value", write)
    three = kb.enable_knob_enhance(include_press=True)
    assert three["slots"][:2] == two["slots"] and three["via_keys"]["press"] == "f15"
    assert fake.keymap[0][6][8] == 0x6A
    assert kb.enable_knob_enhance(include_press=False) == two
    assert fake.keymap == before
    write.assert_not_called()


def test_starts_from_offline_transaction_and_checks_live_on_demand(tmp_path, monkeypatch):
    monkeypatch.setenv("NEOS75_HOME", str(tmp_path))
    monkeypatch.setattr(knob_mac, "_worker", lambda *a: pytest.fail("unexpected native process"))
    fake = FakeVia()
    initial = KeyboardControl(tmp_path / "fake-keyboard", simulated=True, opener=lambda: via.Keyboard(fake))
    expected = initial.enable_knob_enhance()["via_keys"]
    engine = Engine(Settings(run_on_start=False), fake=True, config=tmp_path / "pages.json", log_stdout=False)
    try:
        assert engine.knobs.status()["via_enhanced_keys"] == expected
        blocked = Mock(side_effect=AssertionError("offline status opened VIA"))
        monkeypatch.setattr(engine.kb, "_opener", blocked)
        assert engine.knob_settings()["status"]["via_enhanced"]["via_keys"] == expected
        blocked.assert_not_called()
    finally:
        engine.close()


def test_readback_mismatch_and_already_restored(keyboard, monkeypatch):
    fake, kb = keyboard
    original = copy.deepcopy(fake.enc)
    write = fake.set_encoder_value

    def ignore_ccw(layer, index, cw, value):
        if cw or value != 0x69:
            write(layer, index, cw, value)

    monkeypatch.setattr(fake, "set_encoder_value", ignore_ccw)
    with pytest.raises(via.ViaError, match="校验失败"):
        kb.enable_knob_enhance()
    assert fake.enc == original and not kb.knob_enhance_path.exists()
    monkeypatch.setattr(fake, "set_encoder_value", write)
    kb.enable_knob_enhance()
    fake.enc = original  # user already restored both originals
    monkeypatch.setattr(fake, "set_encoder_value", Mock(side_effect=AssertionError("duplicate write")))
    assert kb.restore_knob_enhance()["conflicts"] == [] and not kb.knob_enhance_path.exists()


@pytest.mark.parametrize("serial", [True, False])
def test_swapped_keyboard_preserves_journal(tmp_path, serial):
    a, b = FakeVia(), FakeVia()
    if not serial:
        a.set_key(1, 1, 1, 0x04)
    saved_serial = "A" if serial else None
    kb = KeyboardControl(tmp_path, opener=lambda: via.Keyboard(a, connection="wired", serial=saved_serial))
    kb.enable_knob_enhance(include_press=True)
    journal = kb.knob_enhance_path.read_bytes()
    device = json.loads(journal)["device"]
    assert device["connection"] == "wired" and device["serial"] == saved_serial and len(device["fingerprint"]) == 64
    swapped = KeyboardControl(tmp_path, opener=lambda: via.Keyboard(b, connection="wired", serial="B" if serial else None))
    if serial:
        b.enc = copy.deepcopy(a.enc)
        b.keymap = copy.deepcopy(a.keymap)
    before = copy.deepcopy((b.keymap, b.enc))
    with pytest.raises(ValueError, match="设备不匹配"):
        swapped.restore_knob_enhance()
    assert swapped.knob_enhance_path.read_bytes() == journal and (b.keymap, b.enc) == before
    assert not swapped.restore_knob_enhance(force=True)["slots"]


@pytest.mark.parametrize("press", [False, True])
def test_choose_unused_sentinels_across_layers(keyboard, press):
    fake, kb = keyboard
    fake.set_key(1, 1, 1, 0x68)
    fake.set_encoder_value(1, 1, False, 0x6F)
    expected = {"cw": "f14", "ccw": "f15", **({"press": "f16"} if press else {})}
    assert kb.enable_knob_enhance(include_press=press)["via_keys"] == expected
    assert kb.enable_knob_enhance(include_press=press)["via_keys"] == expected
    kb.restore_knob_enhance()
    assert fake.get_key(1, 1, 1) == 0x68 and fake.get_encoder_value(1, 1, False) == 0x6F


def test_sentinel_exhaustion_performs_no_writes(keyboard, monkeypatch):
    fake, kb = keyboard
    for i in range(7):
        fake.set_key(1, 2, i, 0x68 + i)
    fake.set_encoder_value(1, 1, True, 0x6F)
    for method in ("set_key", "set_encoder_value"):
        monkeypatch.setattr(fake, method, Mock(side_effect=AssertionError("unexpected write")))
    with pytest.raises(ValueError, match="F13.*F20.*旋钮"):
        kb.enable_knob_enhance()
    assert not kb.knob_enhance_path.exists()


@pytest.mark.parametrize("platform,helper", [("darwin", None), ("win32", "helper"), ("linux", None)])
def test_missing_listener_blocks_only_enable(tmp_path, monkeypatch, platform, helper):
    monkeypatch.setattr(Engine, "_tick_loop", lambda self: None)
    engine = Engine(Settings(run_on_start=False), fake=True, config=tmp_path / "pages.json", log_stdout=False)
    try:
        engine.enable_knob_enhance()
        monkeypatch.setattr(engine, "fake", False)  # retain the fake keyboard transport
        monkeypatch.setattr(sys, "platform", platform)
        monkeypatch.setattr("neos75screen.service.engine.helper_path", lambda: helper)
        with pytest.raises(ValueError, match="Neos75Helper"):
            engine.enable_knob_enhance()
        assert engine.kb.knob_enhance_status()["active"]
        assert not engine.restore_knob_enhance()["active"]
    finally:
        engine.close()


def test_mac_key_validation_and_windows_config_load(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    def mapping(text):
        return {"volume": {"cw": {"action": "keys", "keys": text}}}

    for key in ("capslock", "insert", "help", "numlock", *knob_mac.MEDIA_KEYS):
        assert knobmap.validate(mapping(key))["volume"]["cw"]["keys"] == key
    sender = knob_mac.MacInputSender()
    sender._send = Mock()
    for media in knob_mac.MEDIA_KEYS:
        sender.keys(knobmap.parse_keys(media))
        sender._send.assert_called_with("media", name=media)
    for key in ("printscreen", "scrolllock", "pause", "apps", "menu", "browser_back", "browser_home",
                "browser_refresh", "browser_forward", "mail", "mycomputer", "media_stop", "Ctrl+mute"):
        with pytest.raises(ValueError, match="macOS"):
            knobmap.validate(mapping(key))
    path = tmp_path / "knobs.json"
    path.write_text(json.dumps(mapping("browser_back")))
    assert knobmap.load(path) == knobmap.default_config()
    monkeypatch.setattr(sys, "platform", "win32")
    assert knobmap.load(path)["volume"]["cw"]["keys"] == "browser_back"


def test_reenable_after_manual_collision_retains_originals(keyboard):
    fake, kb = keyboard
    original = copy.deepcopy(fake.enc)
    kb.enable_knob_enhance()
    fake.set_key(1, 1, 2, 0x68)
    status = kb.enable_knob_enhance()
    assert status["via_keys"] == {"cw": "f15", "ccw": "f14"}
    assert kb.restore_knob_enhance()["conflicts"] == []
    assert fake.enc == original and fake.get_key(1, 1, 2) == 0x68


def test_native_knob_listener_schedules_hid_once_for_both_modes():
    swift = (Path(__file__).resolve().parents[2] / "native/macos/KnobSupport.swift").read_text(encoding="utf-8")
    listener = swift.split("func listenKnobs(", 1)[1].split("\n}", 1)[0]
    # A second registration aborts on macOS 27. The nested HID wait must not re-enter the Quartz tap.
    assert "CFRunLoopAddCommonMode(loop, state.hidMode)" in listener
    for call in ("IOHIDManagerScheduleWithRunLoop", "IOHIDManagerUnscheduleFromRunLoop"):
        assert listener.count(call + "(") == 1
        assert f"{call}(manager, loop, CFRunLoopMode.commonModes.rawValue)" in listener
    assert "CFRunLoopAddSource(loop, source, .defaultMode)" in listener


def test_native_shortcut_codes_match_mac_validation():
    swift = (Path(__file__).resolve().parents[2] / "native/macos/KnobSupport.swift").read_text(encoding="utf-8")
    for token, code in {"capslock": 0x39, "insert": 0x72, "help": 0x72, "numlock": 0x47}.items():
        assert token in knob_mac.MAC_SUPPORTED_KEYS
        match = re.search(rf'"{token}": (0x[0-9a-fA-F]+|[0-9]+)', swift)
        assert match and int(match.group(1), 0) == code
    media_codes = re.search(r'let mediaCodes = \[(.*?)\]', swift, re.S)
    assert set(re.findall(r'"(\w+)":', media_codes.group(1))) == knob_mac.MEDIA_KEYS


def test_knob_mapper_refresh_permissions_retries_failed_hook_and_recycles_sender(monkeypatch):
    import time

    monkeypatch.setattr(sys, "platform", "darwin")
    attempts = 0
    started_hooks = []

    class FakeHook:
        def __init__(self, on_event, **kwargs):
            self.stopped = False

        def start(self):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise knob_mac.KnobError("permission_denied", "请授予输入监控权限")
            started_hooks.append(self)

        def stop(self):
            self.stopped = True

    sender = Mock()
    cfg = knobmap.default_config()
    cfg["volume"]["press"] = {"action": "play_pause"}
    mapper = knobmap.KnobMapper(cfg, sender=sender, hook_factory=FakeHook)
    mapper.start()
    try:
        # Wait for initial failed start to finish.
        deadline = time.monotonic() + 2.0
        while mapper.hook_error_code != "permission_denied" and time.monotonic() < deadline:
            time.sleep(0.01)
        assert mapper.status()["hook"] is False
        assert mapper.hook_error_code == "permission_denied"

        # After permissions are granted, refresh_permissions recycles the macOS sender and starts the hook.
        mapper.refresh_permissions()
        assert sender.close.call_count == 1
        assert mapper.status()["hook"] is True
        assert mapper.hook_error_code is None
        assert len(started_hooks) == 1
    finally:
        mapper.stop()
