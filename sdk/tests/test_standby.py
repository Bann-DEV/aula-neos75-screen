"""Screen-only policy with a monotonic fake clock; never operate the desktop session."""
from __future__ import annotations

import pytest

from neos75screen.service.paths import Settings
from neos75screen.service.standby import Policy, validate


def policy(**values):
    return Policy(validate({"enabled": True, "mode": "both", **values}), 0)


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


def test_settings_partial_update_and_persistence(tmp_path):
    s = Settings()
    assert not s.standby["enabled"]
    s.update({"standby": {"enabled": True, "trigger": "lock"}})
    s.update({"standby": {"ink": "ice", "scene": "rain"}})
    s.save(tmp_path / "settings.json")
    restored = Settings.load(tmp_path / "settings.json")
    assert restored.standby == s.standby and s.standby["trigger"] == "lock"
    assert Settings().standby != s.standby


@pytest.mark.parametrize("bad", [None, {"mode": "teapot"}, {"trigger": "motion"}, {"scene": "../custom"},
                                 {"enabled": 1}, {"minutes": True}, {"duration": 0}, {"duration": 61},
                                 {"trigger": "idle", "mode": "both", "minutes": 15, "off_minutes": 15}])
def test_reject_invalid_settings(bad):
    with pytest.raises(ValueError):
        Settings().update({"standby": bad})
