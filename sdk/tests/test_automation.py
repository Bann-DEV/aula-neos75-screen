"""Rules are inert without explicit bindings. All rule clocks here are synthetic."""
from types import SimpleNamespace

import pytest
from PIL import Image, ImageChops

from neos75screen.service import automation as auto
from neos75screen.service.paths import Settings


RULE = dict(contract="system.stats@1", field="gpu", op="gte", value="75", target="performance")


def test_priority_debounce_manual_override_and_exit():
    cfg = auto.validate({"enabled": True, "rules": [RULE, {**RULE, "effect": "off", "target": ""}]})
    engine = SimpleNamespace(settings=SimpleNamespace(automation=cfg),
                             providers=SimpleNamespace(owners={"system.stats@1": "stats"}),
                             capabilities={}, companions=SimpleNamespace(watch=lambda _: None))
    runtime = auto.Rules(engine)
    runtime.configure(cfg, True)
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
    edge = auto.Edge()
    rule = {**auto.RULE, "op": "soon", "value": "10", "effect": "banner", "enter": 0}
    event = lambda t: auto.match(rule, [{"start": 601000}, {"start": 605000}], t)
    assert not edge.step(rule, event(0), 0)
    assert edge.step(rule, event(1000), 1)
    assert not edge.step(rule, event(7000), 7)
    assert edge.step(rule, event(601000), 601)
    base = Image.new("RGB", (480, 360), "blue")
    base.info["neos_media_key"] = (1, 0)
    out = auto.banner(base, "会议将在 5 分钟后开始" * 5)
    assert ImageChops.difference(base, out).getbbox()[3] <= 48
    assert base.getpixel((24, 24)) == (0, 0, 255)
    assert "neos_media_key" not in out.info


@pytest.mark.parametrize("bad", [{"enter": True}, {"exit": -1}, {"field": []}, {"value": "nan"},
                                 {"target": "/tmp/a.html"}, {"effect": "shell"}, {"contract": "gpu"}])
def test_validation(bad):
    with pytest.raises(ValueError):
        Settings().update({"automation": {"rules": [{**RULE, **bad}]}})
    assert Settings().automation == auto.DEFAULTS


def test_standby_page_must_come_from_library(tmp_path):
    private = tmp_path / "private.html"
    private.write_text("<body></body>")
    with pytest.raises(ValueError):
        Settings().update({"standby": {"scene": "page:" + str(private)}})
    assert auto.resolve_page("not_installed", ()) is None
    assert auto.resolve_page("private?color=blue", [tmp_path]).query == "color=blue"


def test_events_skip_replay_and_refresh_identical_notifications():
    edge = auto.Edge()
    rule = {**auto.RULE, "op": "event", "value": "build"}
    event = {"source": "build", "text": "完成", "id": 1}
    assert not edge.event(rule, event, 0)  # retained on first subscription
    assert not edge.event(rule, event, 1)
    assert edge.event(rule, {**event, "id": 2}, 2)
    assert edge.event(rule, {**event, "id": 3}, 6)
    assert edge.event(rule, {**event, "id": 3}, 10)
    assert not edge.event(rule, {**event, "id": 3}, 11)
    assert not edge.event(rule, {**event, "id": 4, "source": "chat"}, 12)


def test_legacy_standby_joins_master_switch(tmp_path):
    before = Settings().update({"standby": {"enabled": True, "scene": "rain"}})
    assert before.automation["enabled"]
    before.update({"automation": {"enabled": False}})
    before.save(tmp_path / "settings.json")
    after = Settings.load(tmp_path / "settings.json")
    assert after.standby["enabled"] and not after.automation["enabled"]
