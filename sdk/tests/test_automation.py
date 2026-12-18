"""Rules are inert without explicit bindings. All rule clocks here are synthetic."""
from types import SimpleNamespace

import json

import pytest
from PIL import Image, ImageChops

from neos75screen.service import automation as auto
from neos75screen.service.paths import Settings


RULE = dict(contract="system.stats@1", field="gpu", op="gte", value="75")


def test_priority_debounce_manual_override_and_exit():
    runtime = runtime_for(scene([PAGE], enter=2, exit=5), scene([{"action": "off"}], enter=2, exit=5))
    cfg = runtime.config
    sample = lambda t, gpu: runtime.sample(t, {"system": {"gpu": gpu}})
    assert not sample(0, 75)
    assert not sample(1, 50)
    assert not sample(2, 90)
    assert sample(4, 90)["display"] == ("page", "performance")
    assert sample(5, 60)["display"][0] == "page"
    assert not sample(10, 60)
    runtime.activity(11)
    assert not sample(12, 99)
    assert not sample(70, 99)
    assert sample(71, 99)["display"][0] == "page"
    runtime.configure(cfg, False)
    assert not sample(72, 99)


def test_event_once_and_non_destructive_strip():
    edge = auto.Edge.compile(scene([BANNER]))
    rule = {**auto.TRIGGER, "op": "soon", "value": "10", "enter": 0}
    event = lambda t: edge.outputs(rule, [{"start": 601000}, {"start": 605000}], t / 1000, t)
    assert not event(0)
    assert event(1000)
    assert not event(7000)
    assert event(601000)
    base = Image.new("RGB", (480, 360), "blue")
    base.info["neos_media_key"] = (1, 0)
    out = auto.banner(base, "会议将在 5 分钟后开始" * 5)
    assert ImageChops.difference(base, out).getbbox()[3] <= 48
    assert base.getpixel((24, 24)) == (0, 0, 255)
    assert "neos_media_key" not in out.info


@pytest.mark.parametrize("bad", [{"enter": True}, {"exit": -1}, {"field": []}, {"value": "nan"},
                                 {"contract": "gpu"}])
def test_validation(bad):
    with pytest.raises(ValueError):
        Settings().update({"automation": {"shortcuts": [scene([PAGE], **bad)]}})
    assert Settings().automation == auto.validate({})


def test_standby_page_must_come_from_library(tmp_path):
    private = tmp_path / "private.html"
    private.write_text("<body></body>")
    with pytest.raises(ValueError):
        runtime_for(scene([{"action": "saver", "target": str(private)}]))
    assert auto.resolve_page("not_installed", ()) is None
    assert auto.resolve_page("private?color=blue", [tmp_path]).query == "color=blue"


def test_events_skip_replay_and_refresh_identical_notifications():
    edge = auto.Edge.compile(scene([BANNER]))
    rule = {**auto.TRIGGER, "op": "event", "value": "build"}
    notify = lambda value, t: edge.outputs(rule, value, t, 0)
    event = {"source": "build", "text": "完成", "id": 1}
    assert not notify(event, 0)  # retained on first subscription
    assert not notify(event, 1)
    assert notify({**event, "id": 2}, 2)
    assert notify({**event, "id": 3}, 6)
    assert notify({**event, "id": 3}, 10)
    assert not notify({**event, "id": 3}, 11)
    assert not notify({**event, "id": 4, "source": "chat"}, 12)


def test_legacy_standby_joins_master_switch(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"standby": {"enabled": True, "scene": "rain", "mode": "both"}}))
    before = Settings.load(path)
    assert before.automation["enabled"]
    before.update({"automation": {"enabled": False}})
    before.save(tmp_path / "settings.json")
    after = Settings.load(tmp_path / "settings.json")
    assert after.automation["shortcuts"][0]["enabled"] and not after.automation["enabled"]


def scene(steps, **changes):
    return {"name": "专注", "trigger": {**RULE, "enter": 0, "exit": 0, **changes}, "steps": steps}


def runtime_for(*rules):
    cfg = auto.validate({"enabled": True, "shortcuts": list(rules)})
    engine = SimpleNamespace(settings=SimpleNamespace(automation=cfg),
                             providers=SimpleNamespace(owners={"system.stats@1": "stats"}),
                             capabilities={}, companions=SimpleNamespace(watch=lambda _: None))
    runtime = auto.Rules(engine)
    runtime.configure(cfg, True)
    return runtime


WAIT = {"action": "wait", "seconds": 3}
PAGE = {"action": "page", "target": "performance"}
BANNER = {"action": "banner", "target": "{text}"}


def test_scene_steps_priority_exit_and_restart(tmp_path):
    rule = scene([PAGE, {"action": "status", "target": "focus"}, WAIT, {"action": "off"}])
    runtime = runtime_for(rule, scene([dict(PAGE, target="other")]))
    sample = lambda t, gpu=75: runtime.sample(t, {"system": {"gpu": gpu}})
    assert sample(0) == {"display": ("page", "performance"), "status": "focus"}
    assert not sample(2, 10)
    assert not sample(4, 10)
    assert sample(6)["display"] == ("page", "performance")
    assert sample(9) == {"display": ("off", ""), "status": "focus"}
    runtime.activity(10)
    assert not sample(11)
    settings = Settings().update({"automation": runtime.config})
    settings.save(tmp_path / "settings.json")
    assert Settings.load(tmp_path / "settings.json").automation == runtime.config


def test_scene_events_wait_keep_text_refresh_and_cancel_on_lock():
    runtime = runtime_for(scene([dict(PAGE, seconds=2), WAIT, dict(BANNER, seconds=2)], contract="desktop.notification@1",
                                field="event", op="event", value="*"))
    def sample(t, n):
        return runtime.sample(t, {"desktop.notification@1": {"event": {"id": n, "text": str(n)}}})
    assert not sample(0, 1)
    assert sample(1, 2) == {"display": ("page", "performance")}
    assert not sample(3, 2)
    assert sample(4, 2) == {"banner": "2"}
    assert "display" in sample(5, 3)
    assert "display" in sample(6, 4)
    assert not sample(8, 4)
    assert sample(9, 4) == {"banner": "4"}
    assert not sample(11, 4)
    assert "display" in sample(12, 5)
    runtime.configure(runtime.config, True, locked=True)
    assert not sample(13, 5)
    runtime.configure(runtime.config, True)
    assert not sample(15, 5)


@pytest.mark.parametrize("steps", [None, [], [PAGE, WAIT], [PAGE, {"action": "off"}],
                                  [WAIT] * 16 + [PAGE], [dict(WAIT, seconds=True), PAGE],
                                  [dict(WAIT, seconds=3601), PAGE], [PAGE, {"action": "shell"}],
                                  [dict(PAGE, target="../private")], [dict(PAGE, seconds=3)],
                                  [dict(BANNER, target=False)], [{"action": []}]])
def test_invalid_steps(steps):
    with pytest.raises(ValueError):
        auto.validate({"shortcuts": [scene(steps)]})


def test_lock_and_ambiguous_scene_rejected():
    with pytest.raises(ValueError):
        runtime_for(scene([PAGE], effect="off"))
    lock = scene([{"action": "off"}], contract="desktop.session@1", field="locked", op="eq", value="true")
    runtime = runtime_for(lock)
    runtime.configure(runtime.config, True, locked=True)
    assert runtime.sample(0, {"desktop.session@1": {"locked": True}}) == {"display": ("off", "")}
    with pytest.raises(ValueError):
        runtime_for(dict(lock, steps=[{"action": "off"}, WAIT, PAGE]))


def test_old_file_is_upgraded_without_supporting_old_api(tmp_path):
    old = dict(**auto.TRIGGER, enabled=True, effect="page", target="performance", duration=5)
    old.update(RULE)
    config = {"rules": [old], "enabled": True}
    with pytest.raises(ValueError):
        auto.validate(config)
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"automation": config, "quality": 91}))
    settings = Settings.load(path)
    assert settings.quality == 91
    assert settings.automation["shortcuts"][0]["steps"] == [PAGE]
