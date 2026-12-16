"""Offline GUI restore to the stock firmware matching the screen's installed UI."""
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import struct
from unittest.mock import Mock

import pytest

import make_patch as patch
import patch_screen as flasher
from test_patch_screen import (
    _factory_boot_and_app, _populate_stock_slots, cloud_stock, device_snapshot, offline_only, run_firmware_job,
)


ARGS = ('--restore', '--restore-source', 'baseline')
MODEL = 'ZG06_2.31_V2.0'
CLOUD = 'cloud_20260906_2047'
BUILD = 'V1.0.3 Sep  6 2026 20:47:09'
APP = 'app_8000_7F000.bin'


def sha(data):
    return hashlib.sha256(data).hexdigest()


@pytest.fixture(autouse=True)
def isolation(offline_only, monkeypatch, tmp_path):
    def reject(*args, **kwargs):
        pytest.fail('unexpected network, service or device access')

    monkeypatch.setattr(flasher.urllib.request, 'urlopen', reject)
    for name in ('pause_service', 'resume_service', 'ensure_aula_hub_closed', 'download_official_cloud_stock'):
        monkeypatch.setattr(flasher, name, reject)
    monkeypatch.setattr(flasher, 'DEFAULT_BACKUP_DIR', tmp_path / 'backup')


@pytest.fixture
def baseline(monkeypatch, cloud_stock, run_firmware_job):
    target, image = cloud_stock
    assert target.name == CLOUD and target.build_string == BUILD
    assert len(image) == patch.APP_SIZE and sha(image) == target.sha256
    fetch = Mock(return_value=cloud_stock)
    ui = Mock(return_value=patch.ui_pack_by_name('ui_20260615'))
    monkeypatch.setattr(flasher, 'download_official_cloud_stock', fetch)
    monkeypatch.setattr(flasher, 'read_baseline_ui', ui)

    def run(state='stock', **kwargs):
        options = dict(args=ARGS, probe_model=MODEL, probe_build=BUILD, on_confirm=lambda details: None)
        return run_firmware_job(state, **(options | kwargs))

    return run, fetch, ui


def check_snapshot(details, boot, device, config):
    snapshot = Path(details['snapshot_dir'])
    files = {'bootloader_0000_8000.bin': boot, APP: device, 'config_7F000_80000.bin': config}
    assert json.loads((snapshot / 'sha256.json').read_text('utf-8')) == {k: sha(v) for k, v in files.items()}
    for name, expected in files.items():
        assert (snapshot / name).read_bytes() == expected


def check_success(result, mode, build):
    event = result.terminal
    assert result.rc == 0 and event['type'] == 'done' and event['mode'] == mode
    assert event['restore_source'] == 'baseline' and event['baseline_verified'] is True
    info = event['info']
    assert info['model'] == MODEL and info['build'] == build and info['realtime'] is False
    assert 'path' not in info and not result.resumes


@pytest.mark.parametrize('name', ['ui_20260615', 'ui_20261111'])
def test_ui_requires_known_banner_and_complete_payload_digest(monkeypatch, name):
    pack = patch.ui_pack_by_name(name)
    data = pack.banner.encode().ljust(4097, b'\x00')
    pack = replace(pack, payload_bytes=len(data), payload_sha256=sha(data))
    monkeypatch.setattr(patch, 'UI_PACKS', (pack,))
    session = Mock(spec=['read_external_ui_header', 'read'])
    session.read_external_ui_header.return_value = 'unknown'
    with pytest.raises(ValueError):
        flasher.read_baseline_ui(session)
    session.read.assert_not_called()
    session.read_external_ui_header.return_value = pack.banner
    session.read.return_value = data.ljust(8192, b'\xff')
    assert flasher.read_baseline_ui(session) == pack
    session.read.assert_called_once_with(0x70080000, 8192)
    session.read.return_value = (data[:-1] + b'!').ljust(8192, b'\xff')
    with pytest.raises(ValueError):
        flasher.read_baseline_ui(session)


@pytest.mark.parametrize('state', ['stock', 'patched', 'unknown'])
def test_cloud_baseline_full_backup_before_confirmation_and_exact_result(baseline, cloud_stock, state):
    run, fetch, ui = baseline
    _, cloud = cloud_stock
    boot, factory, config = _factory_boot_and_app()
    device = device_snapshot(patch.TARGETS[0], factory, state)
    if state == 'unknown':
        # A bad vector and dirty last sector must not survive or become a trusted stock backup.
        device = b'x' + device[1:-1] + b'!'

    def confirm(details):
        assert details['mode'] == 'restore' and details['restore_source'] == 'baseline'
        assert details['target'] == CLOUD and details['build_string'] == BUILD
        assert details['stock_sha256'] == sha(cloud)
        check_snapshot(details, boot, device, config)
        if state == 'unknown':
            assert details['backup_dir'] is None
        else:
            saved = flasher.verify_backup_dir(Path(details['backup_dir']), expected_serial='SN', require_manifest=True)
            assert saved == (patch.TARGETS[0], boot, factory, config)

    opened = []
    r = run(state, device_app=device, on_open=opened.append, on_confirm=confirm)
    check_success(r, 'restore', BUILD)
    assert opened == [True] and ui.call_count == 1 and fetch.called
    assert len(r.prompts) == len(r.writes) == 1 and r.prompts[0]['kind'] == 'confirm_write'
    assert r.probes == [20, 85]
    assert r.app == cloud and sha(r.app) == cloud_stock[0].sha256
    assert r.writes[0] == cloud[:len(r.writes[0])]
    if state == 'unknown':
        assert len(r.writes[0]) == patch.APP_SIZE and not r.backup.exists()


@pytest.mark.parametrize('reply', ['cancel', 'continue'])
def test_baseline_requires_explicit_confirmation_and_preserves_backup(baseline, reply):
    run, _, _ = baseline
    r = run('patched', existing=True, reply=reply)
    assert r.rc == 0 and r.terminal['mode'] == 'cancelled' and not r.terminal.get('baseline_verified')
    assert len(r.prompts) == 1 and not r.writes and not r.probes and not r.resumes
    assert r.app == device_snapshot(patch.TARGETS[0], r.stock, 'patched')
    assert (r.backup / APP).read_bytes() == r.stock


@pytest.mark.parametrize('location', ['backup_dir', 'snapshot_dir'])
def test_baseline_rechecks_originals_after_confirmation(baseline, location):
    run, _, _ = baseline

    def change(details):
        path = Path(details[location]) / APP
        path.write_bytes(path.read_bytes()[:-1] + b'!')

    r = run('patched', existing=True, on_confirm=change)
    assert r.rc == 1 and r.terminal['type'] == 'error' and len(r.prompts) == 1
    assert not r.writes and not r.probes and not r.resumes


@pytest.mark.parametrize('state', ['patched', 'unknown'])
def test_erase_failure_uses_only_verified_rollback_bytes(baseline, cloud_stock, state):
    run, _, _ = baseline
    r = run(state, fail_once=True)
    assert r.rc == 1 and r.terminal['type'] == 'error' and not r.probes and not r.resumes
    attempt, recovery = r.writes
    safe_stock = r.stock if state == 'patched' else cloud_stock[1]
    assert attempt == cloud_stock[1][:len(attempt)]
    assert recovery == safe_stock[:len(recovery)] and r.app == safe_stock


@pytest.mark.parametrize('bad', ['offline', 'wrong_target', 'wrong_sha', 'truncated'])
def test_invalid_cloud_source_never_enters_dfu(baseline, cloud_stock, bad):
    run, fetch, _ = baseline
    target, cloud = cloud_stock
    if bad == 'offline':
        fetch.side_effect = OSError('simulated offline')
    elif bad == 'wrong_target':
        fetch.return_value = patch.TARGETS[0], _factory_boot_and_app()[1]
    elif bad == 'wrong_sha':
        altered = cloud[:-1] + b'!'
        fetch.return_value = replace(target, sha256=sha(altered)), altered
    else:
        fetch.return_value = target, cloud[:-1]
    # The offline_only fixture makes enter_dfu_via_hid fail this test immediately if invoked.
    opened = []
    r = run('hid', probe_build=patch.TARGETS[0].build_string, on_open=opened.append)
    assert fetch.called and not opened and r.rc == 1 and r.terminal['type'] == 'error'
    assert not r.prompts and not r.writes and not r.resumes


def test_offline_in_dfu_is_read_only(baseline):
    run, fetch, _ = baseline
    fetch.side_effect = OSError('simulated offline')
    r = run()
    assert fetch.called and r.rc == 1 and r.terminal['type'] == 'error'
    assert not r.prompts and not r.writes and r.app == r.stock


def test_unknown_bootloader_rejected_even_if_app_is_supported(baseline):
    run, _, _ = baseline
    boot = bytearray(_factory_boot_and_app()[0])
    boot[0x200] ^= 1
    r = run(device_boot=bytes(boot))
    assert r.rc == 1 and r.terminal['type'] == 'error' and not r.prompts and not r.writes


@pytest.fixture
def november(monkeypatch, cloud_stock):
    """A synthetic stock image for each of the two official November layouts."""
    beta = patch.target_by_name('beta_20261111_0021')
    raw = bytearray(b'\xaa' * (beta.alt_content_end - patch.BASE))
    struct.pack_into('<II', raw, 0, 0x2000d200, 0x81bd)
    _populate_stock_slots(raw, beta)
    stripped = bytes(raw).ljust(patch.APP_SIZE, b'\xff')
    raw.extend(bytes.fromhex('ffff00104255000155464410ff61ab87'))
    full = bytes(raw).ljust(patch.APP_SIZE, b'\xff')
    target = replace(beta, sha256=sha(full), alt_stock_sha256=sha(stripped), raw_sha256=sha(raw))
    monkeypatch.setattr(patch, 'TARGETS', (*patch.TARGETS[:2], target))
    return target, full, stripped


@pytest.mark.parametrize('suffix', [True, False])
def test_november_rebuilds_local_stock_preserving_suffix_without_downloading(baseline, november, suffix):
    run, fetch, ui = baseline
    target, full, stripped = november
    ui.return_value = target.paired_ui_pack()
    stock = full if suffix else stripped
    patched = bytearray(stock)
    offset = target.init_table[0] - patch.BASE
    patched[offset:offset + 4] = bytes(4)
    patched[target.code_addr - patch.BASE] = 0x42
    r = run('patched', device_app=bytes(patched), probe_build=target.build_string)
    check_success(r, 'restore', target.build_string)
    assert not fetch.called and r.app == stock and len(r.writes) == 1
    details = r.prompts[0]['details']
    assert details['target'] == target.name and details['stock_sha256'] == sha(stock)
    assert (Path(details['backup_dir']) / APP).read_bytes() == stock


@pytest.mark.parametrize('state,pack', [
    ('stock', 'ui_20261111'), ('unknown', 'ui_20261111'), ('november', 'ui_20260615'),
])
def test_baseline_never_crosses_ui_generations(baseline, november, state, pack):
    run, _, ui = baseline
    ui.return_value = patch.ui_pack_by_name(pack)
    device = {'november': november[1], 'unknown': bytes(patch.APP_SIZE)}.get(state)
    r = run(state, device_app=device)
    assert r.rc == 1 and r.terminal['type'] == 'error'
    assert not r.prompts and not r.writes and not r.probes


@pytest.mark.parametrize('serial', ['SN', 'other'])
def test_damaged_november_requires_this_devices_verified_backup(baseline, november, serial):
    run, fetch, ui = baseline
    target, _, stock = november
    boot, _, config = _factory_boot_and_app()
    ui.return_value = target.paired_ui_pack()
    flasher.ensure_verified_backup(flasher.DEFAULT_BACKUP_DIR, boot, stock, config, target, device_serial=serial)
    r = run('unknown', device_app=bytes(patch.APP_SIZE), probe_build=target.build_string)
    assert not fetch.called and (r.backup / APP).read_bytes() == stock
    if serial == 'SN':
        check_success(r, 'restore', target.build_string)
        assert r.app == stock and len(r.writes) == 1
    else:
        assert r.rc == 1 and not r.prompts and not r.writes


def test_ui_read_failure_never_defaults_to_cloud(baseline):
    run, _, ui = baseline
    ui.side_effect = OSError('unreadable UI')
    r = run('unknown')
    assert ui.called and r.rc == 1 and not r.prompts and not r.writes


@pytest.mark.parametrize('probe', [
    {'probe_build': 'V1.0.3 Sep  6 2026 23:18:16'}, {'probe_realtime': True}, {'probe_model': 'wrong model'},
])
def test_wrong_boot_reply_cannot_trigger_success_or_second_erase(baseline, probe):
    run, _, _ = baseline
    r = run(**probe)
    assert r.rc == 1 and r.terminal['type'] == 'error' and not r.terminal.get('baseline_verified')
    assert len(r.writes) == 1 and r.probes[0] == 20 and not r.resumes


@pytest.mark.parametrize('auto_boot', [True, False])
def test_already_baseline_waits_read_only_for_normal_boot(baseline, cloud_stock, auto_boot):
    run, _, _ = baseline
    r = run('baseline', device_app=cloud_stock[1], auto_boot=auto_boot)
    assert not r.prompts and not r.writes and not r.resumes
    if auto_boot:
        check_success(r, 'already_stock', BUILD)
        assert r.probes == [200, 265]
    else:
        assert r.rc == 1 and r.terminal['type'] == 'error' and not r.probes


@pytest.mark.parametrize('option', [
    '--yes', '--force', '--allow-unknown-bootloader', '--allow-unapproved-build', '--allow-unregistered-patch',
])
def test_baseline_disallows_shortcuts(option):
    with pytest.raises(SystemExit) as exc:
        flasher.main(['--gui-json', *ARGS, option])
    assert exc.value.code == 2


def test_dry_run_plans_full_cloud_digest_without_usb(baseline, cloud_stock, capsys):
    _, fetch, ui = baseline
    assert flasher.main([*ARGS, '--dry-run', '--input', str(patch.BACKUP)]) == 0
    out = capsys.readouterr().out
    plan = json.loads(out[out.index('{'):])
    assert plan['target'] == CLOUD and plan['stock_sha256'] == sha(cloud_stock[1])
    assert fetch.called and not ui.called
