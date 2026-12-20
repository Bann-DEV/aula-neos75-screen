"""Driver selection tests never install a driver or request elevation."""
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'tools'))
import screen_driver as driver


def facts(mode):
    hw, name, cls, _ = driver.TARGETS[mode]
    return hw + r'\test', name, [cls], 'WinUSB' if mode == 'hid' else '', 0 if mode == 'hid' else 28


@pytest.mark.parametrize('mode', ['dfu', 'hid'])
def test_only_exact_screen_and_expected_driver_state(mode):
    instance, name, compatible, service, problem = facts(mode)
    assert driver.eligible(mode, *facts(mode))
    for wrong in [r'USB\VID_1EA7&PID_4884&MI_01\test', r'USB\VID_6D66&PID_8572\test',
                  instance.replace(r'\test', r'&MI_01\test'), facts('dfu' if mode == 'hid' else 'hid')[0]]:
        assert not driver.eligible(mode, wrong, name, compatible, service, problem)
    assert not driver.eligible(mode, instance, 'AULA-Neos75', compatible, service, problem)
    assert not driver.eligible(mode, instance, name, ['USB\\COMPOSITE'], service, problem)
    assert not driver.eligible(mode, instance, name, compatible, 'HidUsb', problem)
    assert not driver.eligible(mode, instance, name, compatible, service, 10)


@pytest.mark.parametrize('mode', ['dfu', 'hid'])
def test_authorization_is_bound_to_original_instance(mode, monkeypatch):
    before = facts(mode)
    after = (*before[:3], driver.TARGETS[mode][3], 0)
    install, elevate = Mock(), Mock(return_value=0)
    monkeypatch.setattr(driver, '_install', install)
    monkeypatch.setattr(driver, '_elevate', elevate)
    monkeypatch.setattr(driver, '_inspect', Mock(side_effect=[before, before, after, before, ('different', *after[1:])]))
    monkeypatch.setattr(sys, 'platform', 'win32')
    assert driver.main([mode, driver._digest('different')]) == 21
    install.assert_not_called()
    driver.bind(mode)
    elevate.assert_called_once_with(mode, driver._digest(before[0]))
    with pytest.raises(RuntimeError, match='原屏幕'):
        driver.bind(mode)


def test_uac_refusal_and_failed_switch_do_not_retry(monkeypatch):
    elevate = Mock(side_effect=[driver.AuthorizationCancelled(), 23, 24])
    monkeypatch.setattr(driver, '_inspect', facts)
    monkeypatch.setattr(driver, '_elevate', elevate)
    monkeypatch.setattr(sys, 'platform', 'win32')
    with pytest.raises(driver.AuthorizationCancelled):
        driver.bind('hid')
    with pytest.raises(RuntimeError, match='23'):
        driver.bind('dfu')
    with pytest.raises(RuntimeError, match='重启'):
        driver.bind('hid')
    assert elevate.call_count == 3


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows inbox INFs')
def test_inbox_drivers_are_selectable_offline():
    subprocess.run([sys.executable, '-I', '-S', '-B', driver.__file__, 'check-infs'], check=True)
