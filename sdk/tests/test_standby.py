"""Screen-only policy with a monotonic fake clock; never operate the desktop session."""
from __future__ import annotations

import pytest

from neos75screen.service.paths import Settings
from types import SimpleNamespace

from neos75screen.service import automation
from neos75screen.service.standby import Standby


def policy(trigger="either", scene="aquarium", mode="both", keep_media=True):
    # Recreate the full behavior using a user-created shortcut, without any builtin identifier.
    field = {"lock": "locked", "display": "display_off", "either": "inactive",
             "idle": "idle_quiet" if keep_media else "idle"}[trigger]
    condition = dict(contract="desktop.session@1", field=field, value="true", enter=0, exit=0)
    if trigger == "idle":
        condition.update(op="gte", value="900" if mode == "off" else "300")
    steps = []
    if mode != "off":
        steps.append(dict(action="saver", target="neos_" + scene))
    if mode == "both":
        steps.append(dict(action="wait", seconds=600 if trigger == "idle" else 300))
    if mode != "saver":
        steps.append(dict(action="off"))
    config = automation.validate({"enabled": True, "shortcuts": [dict(trigger=condition, steps=steps)]})
    engine = SimpleNamespace(settings=SimpleNamespace(automation=config, dirs=[]), backlight=None,
                             registry=SimpleNamespace(snapshot=()), companions=SimpleNamespace(watch=lambda _: None))
    controller = Standby(engine, None)
    controller.ready = True
    session = controller.policy
    session.last_input = session.last_media = 0

    def stage(now):
        controller.rules.next_sample = 0
        return controller._decide(False, now, {})[0]

    return SimpleNamespace(update=session.update, activity=session.activity, stage=stage)


@pytest.mark.parametrize("first", ["locked", "display_off"])
@pytest.mark.parametrize("release", ["locked", "display_off"])
def test_overlapping_events_keep_one_deadline(first, release):
    p = policy()
    p.update(5, **{first: True})
    assert p.stage(5) == "aquarium"
    p.update(180, display_off=True, locked=True)
    p.update(200, display_off=True, locked=True)
    assert p.stage(304.9) == "aquarium"
    assert p.stage(305) == "off"
    p.update(306, **{release: False})
    assert p.stage(306) == "off"
    p.update(310, locked=False, display_off=False)
    assert p.stage(310) is None
    p.update(360, display_off=True)
    assert p.stage(360) == "aquarium"
    p.update(361, display_off=False)
    assert p.stage(760) is None


def test_lock_precedence_and_page_privacy():
    p = policy(trigger="lock", scene="clock")
    p.update(1, display_off=True)
    assert p.stage(1) is None
    p.update(2, locked=True)
    p.activity(3)
    assert p.stage(4) == "off"
    p.update(5, locked=False)
    assert p.stage(6) is None
    p = policy(trigger="display", scene="rain", mode="saver")
    p.update(1, locked=True)
    assert p.stage(1) == "mask"
    p.update(2, display_off=True)
    assert p.stage(600) == "rain"
    p.update(610, locked=False)
    p.activity(615)
    assert p.stage(615) is None
    p.update(616, locked=True)
    assert p.stage(616) == "mask"


def test_idle_is_cumulative_media_hold_and_real_input():
    p = policy(trigger="idle")
    p.update(299, seconds=999)
    assert p.stage(299) is None
    assert p.stage(300) == "aquarium"
    p.update(400, playing=True)
    assert p.stage(400) is None
    p.update(600, playing=False)
    assert p.stage(899) is None
    assert p.stage(900) == "aquarium"
    assert p.stage(1500) == "off"
    p.update(1510, playing=True)
    assert p.stage(1510) == "off"
    p.update(1511, seconds=0)
    assert p.stage(1511) is None
    p = policy(trigger="idle", mode="off", keep_media=False)
    p.update(900, playing=True, seconds=900)
    assert p.stage(900) == "off"
    p.activity(901)
    assert p.stage(901) is None


def test_lock_ends_a_display_dismissal_and_clears_idle_latch():
    p = policy()
    p.update(10, display_off=True)
    p.activity(11)
    assert p.stage(12) is None
    p.update(13, locked=True)
    assert p.stage(13) == "aquarium"
    assert p.stage(310) == "off"
    p = policy(trigger="idle")
    p.update(900, seconds=900)
    assert p.stage(900) == "off"
    p.update(910, locked=True)
    assert p.stage(910) == "mask"
    p.update(920, locked=False, seconds=920)
    assert p.stage(920) is None


def test_builtin_cannot_be_deleted_or_duplicated(tmp_path):
    s = Settings()
    item, = s.automation["shortcuts"]
    assert not item["enabled"]
    item["enabled"] = True
    item["steps"] = [dict(action="saver", target="neos_rain?ink=ice")]
    s.update({"automation": {"shortcuts": []}})
    s.save(tmp_path / "settings.json")
    restored = Settings.load(tmp_path / "settings.json")
    assert restored.automation["shortcuts"] == [item]
    assert Settings().automation != s.automation
    with pytest.raises(ValueError):
        s.update({"automation": {"shortcuts": [item, item]}})


def test_safe_animation_only_for_allowlisted_options():
    from neos75screen.service.standby import safe_animation
    assert safe_animation("neos_aquarium?clock=0&water=blue&foo=bar") == ("aquarium", "water=blue&clock=0")
    assert safe_animation("neos_rain?ink=bad") == ("rain", "")
    assert safe_animation("custom") == (None, "")
