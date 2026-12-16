"""Verify release switches against real runtime code, an in-memory DFU device and simulated HID."""
from __future__ import annotations

import json
import struct
import sys
from itertools import permutations

import pytest

import test_patch_screen as fixture
from test_patch_screen import (Machine, dfu_flash, offline_only, patch, patch_screen,  # noqa: F401
                               run_firmware_job)


VERSIONS = (3, 4, 5, 6)
FLAGS = {3: (0x7F, 0), 4: (0x7F, 0), 5: (0xFF, 0x3F), 6: (0xFF, 0x43F)}
BETA = 'beta_20261111_0021'


@pytest.fixture(autouse=True)
def _local_only(tmp_path, monkeypatch):
    monkeypatch.setenv('NEOS75_PREBUILT', str(tmp_path / 'no-bundle'))
    monkeypatch.setattr(patch_screen, 'download_official_cloud_stock',
                        lambda *a, **kw: pytest.fail('switching versions must not fetch a cloud base'))


def _variant(version):
    return 'release' if version == 6 else f'release_v{version}'


def _caps(version):
    flags, flags2 = FLAGS[version]
    return dict(proto_version=2, patch_version=version, flags=flags, flags2=flags2)


def _snapshot(image):
    return image.ljust(patch.APP_SIZE, b'\xff')


def _stock_for(name, stripped):
    """Use verified local inputs only. The Windows factory backup is the standard test input."""
    target = patch.target_by_name(name)
    if name.startswith('factory_'):
        return patch.check_input(fixture._factory_boot_and_app()[1])
    cloud = patch.ROOT / '.tmp' / 'cloud420.bin'
    if name.startswith('cloud_') and cloud.is_file():
        return patch.check_input(cloud.read_bytes())
    # The optional multi-target offline builds can also supply the two official beta layouts.
    for path in (patch.ROOT / '.tmp' / 'v6').glob('*/neos75_rt_release.bin'):
        image = path.read_bytes()
        if patch.digest(image) == target.approved_release_shas[int(stripped)]:
            original, stock, kind = patch.unpatch_to_stock(_snapshot(image))
            assert original == target and kind == 'patched'
            return original, stock
    pytest.skip(f'No verified local sample for {name} (stripped={stripped})')


def _check_hello(path, version):
    m = Machine(_variant(version), build_dir=path)
    m.control(1)
    report, = m.sent
    assert report[5:9] == b'\x01NS\x02'
    assert struct.unpack_from('<H', report, 9)[0] == version
    assert report[25] == FLAGS[version][0]
    if version < 5:
        # V3 and V4 have no flags2 field. At byte 28 the report already ends with its checksum.
        assert report[3] == 24 and sum(report[1:29]) % 256 == 255
    else:
        assert report[3] == 37 and struct.unpack_from('<I', report, 28)[0] == FLAGS[version][1]


def _verified_image(path, target, stock, version, stripped):
    name = target.name
    variant = _variant(version)
    assert patch.RELEASE_VARIANTS[version] == variant and target in patch.release_targets(version)
    assert (patch.RELEASES[version].flags, patch.RELEASES[version].flags2) == FLAGS[version]
    image, meta = patch.build(stock, variant, path / 'source')
    assert meta['patch_version'] == version
    assert meta['sha256'] == patch.approved_sha(target, stock, version=version) == patch.digest(image)
    assert (len(image), meta['sha256']) in target.known_patch_images
    if version < 6:
        pins = {3: patch.V3_RELEASES, 4: patch.V4_RELEASES, 5: patch.V5_RELEASES}
        assert (len(image), meta['sha256']) == pins[version][name][int(stripped)]
        assert 'rt_ep0_setup' not in meta['symbols'] and not patch.ep0_slots(_snapshot(image), target)
        for addr, _ in patch.EP0_IRQ[name]:
            off = addr - patch.BASE
            assert image[off:off + 4] == stock[off:off + 4]
    else:
        assert len(patch.ep0_slots(_snapshot(image), target)) == 2
    _check_hello(path / 'source', version)
    bundle = path / 'bundle'
    folder = bundle if version == 6 else bundle / f'v{version}'
    patch.compile_runtime(target, variant, folder / name)
    packaged, manifest = patch.apply_prebuilt(stock, base_dir=bundle, version=version)
    assert packaged == image and manifest['patch_version'] == version
    if version < 6:
        assert patch.load_prebuilt(target, bundle, version=6) is None
    return image


@pytest.mark.parametrize(('name', 'stripped'), [
    ('factory_20260906_2318', False), ('cloud_20260906_2047', False), (BETA, False), (BETA, True),
])
def test_exact_stock_pins_prebuilt_and_every_supported_switch(tmp_path, name, stripped):
    target, stock = _stock_for(name, stripped)
    assert target.name == name and patch.digest(stock) == target.stock_shas[int(stripped)]
    images = {v: _verified_image(tmp_path / str(v), target, stock, v, stripped)
              for v in VERSIONS if name != BETA or v != 3}
    for previous, version in permutations(images, 2):
        old, new = images[previous], images[version]
        memory = bytearray(_snapshot(old))
        plan = dfu_flash.Plan(patch_screen._pad_patch_write_image(new, bytes(memory)))
        assert plan.end == max(dfu_flash.Plan(old).end, dfu_flash.Plan(new).end)
        for address in plan.sectors:
            offset = address - patch.BASE
            memory[offset:offset + dfu_flash.SECTOR] = plan.sector(address)
        assert bytes(memory) == _snapshot(new), (name, previous, version)
        assert patch.unpatch_to_stock(bytes(memory)) == (target, stock, 'patched')


def _report_legacy_in_fake_device(monkeypatch, version):
    """Override the fixture's V6-only probe and HTTP responses, leaving all checks intact."""
    main = patch_screen.main

    def run(argv):
        # run_firmware_job installs both fakes immediately before it calls main.
        probe = patch_screen.probe_hid_screen
        client, _, _ = patch_screen.pause_service()
        get = client.get

        def status(*args, **kwargs):
            response = get(*args, **kwargs)
            device = response['device']
            if device['state'] == 'connected':
                device['capabilities'].update(_caps(version))
                device['dual_hid']['active'] = False
                device['display_trace']['dual_confirmed'] = 0
            return response

        monkeypatch.setattr(client, 'get', status)
        monkeypatch.setattr(patch_screen, 'probe_hid_screen', lambda: dict(probe(), **_caps(version)))
        return main(argv)

    monkeypatch.setattr(patch_screen, 'main', run)


@pytest.mark.parametrize(('previous', 'version'), list(permutations(VERSIONS, 2)))
def test_switch_official_release_preserves_base_and_erases_old_tail(
        run_firmware_job, monkeypatch, tmp_path, previous, version):
    _, stock, _ = fixture._factory_boot_and_app()
    target, stock = patch.check_input(stock)
    old, _ = patch.build(stock, _variant(previous), tmp_path / 'before')
    assert patch.digest(old) == patch.approved_sha(target, stock, version=previous)
    monkeypatch.setattr(fixture, 'device_snapshot', lambda *_: _snapshot(old))
    if version < 6:
        _report_legacy_in_fake_device(monkeypatch, version)
    monkeypatch.setattr(patch_screen, 'OFFICIAL_UPGRADE_TARGET', 'cloud_20260906_2047')

    result = run_firmware_job('patched', args=('--release-version', str(version)))
    assert result.rc == 0 and result.terminal['mode'] == 'patch', result.terminal
    assert result.probes == [20, 85] and result.resumes == [85]
    assert result.terminal['display_verified']
    assert result.terminal['display']['dual_active'] is (version == 6)
    assert _caps(version).items() <= result.terminal['info'].items()
    prompt, = result.prompts
    details = prompt['details']
    assert details['source_kind'] == 'device_patch' and details['target'] == target.name
    assert details['build_string'] == details['device_build_string'] == target.build_string
    assert details['patch_version'] == version and (details['flags'], details['flags2']) == FLAGS[version]
    assert patch_screen.verify_backup_dir(result.backup, expected_serial='SN', require_manifest=True)[2] == stock

    expected = patch.approved_sha(target, stock, version=version)
    length, = [n for n, digest in target.known_patch_images if digest == expected]
    write, = result.writes
    assert patch.digest(write[:length]) == details['sha256'] == expected
    assert result.app == _snapshot(write[:length])
    assert patch.unpatch_to_stock(result.app) == (target, stock, 'patched')
    plan = dfu_flash.Plan(write)
    assert plan.end == max(dfu_flash.Plan(old).end, dfu_flash.Plan(write[:length]).end)
    if previous == 6:
        assert plan.end > dfu_flash.Plan(write[:length]).end
        assert write[length:] == b'\xff' * (len(plan.padded) - length)
    else:
        # V3 through V5 end in the same sector on both September builds.
        assert len(write) == length
    assert len(patch.ep0_slots(result.app, target)) == (2 if version == 6 else 0)


@pytest.mark.parametrize(('version', 'reported'), [(3, 6), (4, 6), (5, 6), (3, 4), (4, 3)])
def test_wrong_hello_cannot_confirm_a_requested_downgrade(run_firmware_job, monkeypatch, version, reported):
    # V3 and V4 report identical capability bits, so the release number matters too.
    if reported < 6:
        _report_legacy_in_fake_device(monkeypatch, reported)
    result = run_firmware_job('current', args=('--release-version', str(version)), prior_runner=None)
    assert result.rc == 1 and result.terminal['type'] == 'error'
    assert f'V{version}' in result.terminal['message']
    assert f'flags = {FLAGS[version][0]}' in result.terminal['message']
    mismatch, = [e for e in result.events if e.get('phase') == 'hello_mismatch']
    assert mismatch['version'] == reported and (mismatch['flags'], mismatch['flags2']) == FLAGS[reported]
    assert 'path' not in mismatch
    assert result.probes == [20] and len(result.writes) == 1 and not result.resumes
    assert not any(event['type'] == 'done' for event in result.events)


@pytest.mark.parametrize('version', VERSIONS)
def test_explicit_release_cli_dry_run(tmp_path, monkeypatch, capsys, version):
    monkeypatch.setattr(patch_screen, 'REPO', tmp_path)
    rc = patch_screen.main(['--dry-run', '--release-version', str(version), '--input', str(patch.BACKUP)])
    assert rc == 0
    output = capsys.readouterr().out
    plan = json.loads(output[output.index('{'):])
    assert plan['patch_version'] == version and (plan['flags'], plan['flags2']) == FLAGS[version]
    variant = _variant(version)
    assert plan['variant'] == variant and not plan['experimental']
    target, stock = patch.check_input(patch.BACKUP.read_bytes())
    assert plan['patched_sha256'] == plan['approved_sha256'] == patch.approved_sha(target, stock, version=version)

    out = tmp_path / 'cli'
    monkeypatch.setattr(sys, 'argv', ['make_patch.py', '--input', str(patch.BACKUP),
                                     '--variant', variant, '--output', str(out)])
    patch.main()
    assert patch.digest((out / f'neos75_rt_{variant}.bin').read_bytes()) == plan['patched_sha256']


@pytest.mark.parametrize('arg', ['--restore', '--verify-display', '--dual-hid', '--allow-unapproved-build'])
def test_explicit_release_rejects_incompatible_modes(arg, capsys):
    with pytest.raises(SystemExit) as exc:
        patch_screen.main(['--release-version', '4', arg])
    assert exc.value.code == 2 and '--release-version' in capsys.readouterr().err


def test_force_in_dfu_cannot_skip_gui_confirmation():
    with pytest.raises(SystemExit) as exc:
        patch_screen.main(['--gui-json', '--release-version', '4', '--force', '--expect-dfu', '--yes'])
    assert exc.value.code == 2


@pytest.mark.parametrize('version', VERSIONS)
@pytest.mark.parametrize('reply', ['cancel', 'confirm'])
def test_same_version_force_in_dfu_still_requires_gui_confirmation(
        run_firmware_job, monkeypatch, tmp_path, version, reply):
    _, stock, _ = fixture._factory_boot_and_app()
    old, _ = patch.build(stock, _variant(version), tmp_path / 'before')
    monkeypatch.setattr(fixture, 'device_snapshot', lambda *_: _snapshot(old))
    if version < 6:
        _report_legacy_in_fake_device(monkeypatch, version)
    args = ('--release-version', str(version), '--force', '--expect-dfu')
    result = run_firmware_job('patched', args=args, reply=reply, prior_runner=None)
    assert result.rc == 0 and not result.resumes
    prompt, = result.prompts
    assert prompt['kind'] == 'confirm_write'
    assert prompt['details']['patch_version'] == version and prompt['details']['sha256'] == patch.digest(old)
    assert result.app == _snapshot(old)
    if reply == 'cancel':
        assert result.terminal['mode'] == 'cancelled' and not result.writes and not result.probes
    else:
        assert result.terminal['mode'] == 'patch' and result.writes == [old]
        assert result.probes == [20, 85] and not result.terminal['display_verified']


def test_force_rejects_build_changed_between_hid_and_dfu(run_firmware_job, monkeypatch):
    # Both builds support V4. A device swap must still fail before confirmation.
    main = patch_screen.main
    entered = []

    def normal_hid(argv):
        find = patch_screen.find_dfu_device
        monkeypatch.setattr(patch_screen, 'find_dfu_device', lambda: find() if entered else (None, None))
        monkeypatch.setattr(patch_screen, 'unique_screen_path', lambda: None if entered else 'hid')
        monkeypatch.setattr(patch_screen, 'probe_hid_screen', lambda: dict(
            path='hid', model='Neos75', build=patch.target_by_name(BETA).build_string,
            realtime=True, **_caps(6)))
        monkeypatch.setattr(patch_screen, 'enter_dfu_via_hid', lambda expected_path: entered.append(expected_path))
        return main(argv)

    monkeypatch.setattr(patch_screen, 'main', normal_hid)
    result = run_firmware_job('current', args=('--release-version', '4', '--force'), prior_runner=None)
    assert entered == ['hid']
    assert result.rc == 1 and '底包与进入升级模式前不一致' in result.terminal['message'], result.terminal
    assert not result.prompts and not result.writes


def test_v3_rejects_beta_before_requesting_dfu(run_firmware_job, monkeypatch):
    target = patch.target_by_name(BETA)
    assert target not in patch.release_targets(3)
    with pytest.raises(ValueError, match='V3'):
        patch.release_target(target, 3)
    main = patch_screen.main

    def normal_hid(argv):
        # Keep the shared fixture's offline guard on enter_dfu_via_hid.
        monkeypatch.setattr(patch_screen, 'find_dfu_device', lambda: (None, None))
        monkeypatch.setattr(patch_screen, 'unique_screen_path', lambda: 'hid')
        monkeypatch.setattr(patch_screen, 'probe_hid_screen', lambda: dict(
            path='hid', model='Neos75', build=target.build_string, realtime=True, **_caps(6)))
        return main(argv)

    monkeypatch.setattr(patch_screen, 'main', normal_hid)
    result = run_firmware_job('stock', args=('--release-version', '3', '--force'), prior_runner=None)
    assert result.rc == 1 and 'V3' in result.terminal['message'], result.terminal
    assert not result.prompts and not result.writes and not result.resumes


@pytest.mark.parametrize('stripped', [False, True])
def test_v3_rejects_beta_in_dfu_without_erase(run_firmware_job, monkeypatch, stripped):
    target, stock = _stock_for(BETA, stripped)
    with pytest.raises(ValueError, match='V3'):
        patch.approved_sha(target, stock, version=3)
    monkeypatch.setattr(fixture, 'device_snapshot', lambda *_: stock)
    result = run_firmware_job('stock', args=('--release-version', '3', '--force', '--expect-dfu'),
                              prior_runner=None)
    assert result.rc == 1 and 'V3' in result.terminal['message'], result.terminal
    assert not result.prompts and not result.writes and not result.probes
    assert result.app == stock
