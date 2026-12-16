"""Offline EP0 and composite USB selection, pinned images, and rollback tests."""
import itertools
import json
import struct
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import enter_dfu
import flash
import make_patch as patch
import patch_screen as flasher

EP0_OPTIONS = {'ep0': '--ep0-bench', 'lab': '--ep0-lab', 'wide': '--ep0-wide', 'bulk': '--ep0-bulk',
               'dual': '--dual-hid'}
EXPECTED_FLAGS = {None: 0x43F, 'ep0': 0x7F, 'lab': 0xFF, 'wide': 0x1FF, 'bulk': 0x3FF, 'dual': 0x43F}


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    def reject(*args, **kwargs):
        pytest.fail('Unexpected hardware, service or CDN access')

    for name in ('probe_dfu', 'find_dfu_device', 'open_dfu_with_driver_help', 'probe_hid_screen',
                 'enter_dfu_via_hid', 'ensure_aula_hub_closed', 'pause_service', 'download_official_cloud_stock'):
        monkeypatch.setattr(flasher, name, reject)
    monkeypatch.setattr(flash, 'Session', reject)
    monkeypatch.setattr(flasher, 'REPO', tmp_path)
    monkeypatch.setenv('NEOS75_HOME', str(tmp_path / 'profile'))
    monkeypatch.setattr(flasher.dfu_ops, 'FlashMutex', Mock())


@pytest.mark.parametrize('option', EP0_OPTIONS.values())
@pytest.mark.parametrize('args', [
    ['--allow-unapproved-build'], ['--allow-unregistered-patch'], ['--allow-unknown-bootloader'],
    ['--gui-json'], ['--probe-json'], ['--restore'], ['--dry-run', '--ui-image', 'unused'],
])
def test_incompatible_options_rejected_before_probe(option, args):
    with pytest.raises(SystemExit) as exc:
        flasher.main([option, *args])
    assert exc.value.code == 2


@pytest.mark.parametrize('options', list(itertools.combinations(EP0_OPTIONS.values(), 2)))
def test_experimental_variants_are_mutually_exclusive(options):
    with pytest.raises(SystemExit) as exc:
        flasher.main(list(options))
    assert exc.value.code == 2


@pytest.mark.parametrize('path, interface', [(br'\\?\hid#vid_5542&pid_0001&mi_00#test', 0), (b'DevSrvsID:42', -1)])
def test_composite_screen_hid_path_is_opaque(monkeypatch, path, interface):
    """Exercise HID discovery and DFU entry on mocked Windows / macOS hidapi paths."""
    from neos75screen import transport

    hid = Mock()
    entries = [dict(path=path, usage_page=0xFF60, usage=0x61, interface_number=interface,
                    serial_number='bulk-test')]
    hid.enumerate.return_value = entries
    hid.device.return_value.write.return_value = 65
    monkeypatch.setattr(transport, '_hidapi', lambda: hid)
    monkeypatch.setattr(enter_dfu.dfu_ops, 'require_hid_ready', lambda: None)
    assert flasher.unique_screen_path() == path
    hid.enumerate.assert_called_once_with(0x5542, 0x0001)
    enter_dfu.enter_dfu_via_hid(expected_path=path)
    hid.device.return_value.open_path.assert_called_once_with(path)
    hid.device.return_value.write.assert_called_once_with(b'\0' + enter_dfu.ENTER)

    entries[0]['path'] = b'changed-path'
    with pytest.raises(RuntimeError, match='原先探测'):
        enter_dfu.enter_dfu_via_hid(expected_path=path)
    entries.append(dict(entries[0], path=path))
    with pytest.raises(RuntimeError, match='2 个屏幕'):
        enter_dfu.enter_dfu_via_hid(expected_path=path)
    assert hid.device.return_value.write.call_count == 1


@pytest.mark.parametrize('variant', EP0_OPTIONS)
def test_ep0_build_and_restore_are_bound_to_the_exact_stock(variant, tmp_path, monkeypatch, capsys):
    target, stock = patch.check_input(patch.BACKUP.read_bytes())
    size, sha = patch.ep0_fingerprint(stock, variant)
    assert sha not in target.approved_release_shas
    assert (size, sha) not in target.known_patch_images
    monkeypatch.setattr(patch, 'prebuilt_ready', lambda: pytest.fail('EP0 must not use the release bundle'))
    if variant == 'dual':
        run = Mock(wraps=patch.subprocess.run)
        monkeypatch.setattr(patch.subprocess, 'run', run)
    assert flasher.main(['--dry-run', EP0_OPTIONS[variant], '--input', str(patch.BACKUP)]) == 0
    output = capsys.readouterr().out
    plan = json.loads(output[output.index('{'):])
    assert plan['experimental'] and plan['variant'] == variant
    assert plan['patch_version'] == 5 and plan['flags2'] == EXPECTED_FLAGS[variant]
    assert plan['patched_sha256'] == sha and plan['patched_bytes'] == size
    path = tmp_path / 'firmware' / 'build' / 'auto_dryrun' / target.name / f'neos75_rt_{variant}.bin'
    image = path.read_bytes()
    snapshot = image.ljust(patch.APP_SIZE, b'\xff')
    assert patch.ep0_variant(snapshot, target) == variant
    meta = json.loads(path.with_suffix('.json').read_text(encoding='utf-8'))
    assert meta['input_sha256'] == patch.digest(stock)
    if variant in ('lab', 'wide', 'bulk', 'dual'):
        feature_bytes = 1024 if variant == 'lab' else 2048
        assert f'{feature_bytes} 字节的 Feature 报告' in output
        assert int(meta['addrs']['ADDR_LAB_REPORT'], 16) == patch.LAB_REPORT[target.name]
    else:
        assert 'ADDR_LAB_REPORT' not in meta['addrs']
    if variant == 'bulk':
        assert 'HID + USB Bulk' in output and '5542:0001' in output and '仅用 USB Bulk' in output
        site, init, irq = patch.BULK_USB[target.name]
        assert int(meta['addrs']['FN_USBD_INIT'], 16) == init
        assert int(meta['addrs']['FN_USBD_IRQ'], 16) == irq
        assert image[site - patch.BASE:site - patch.BASE + 4] == patch.branch(
            site, int(meta['symbols']['rt_bulk_init'], 16), True)
        vector, = struct.unpack_from('<I', image, 0x8174 - patch.BASE)
        assert vector == int(meta['symbols']['rt_bulk_irq'], 16) | 1
    else:
        assert 'FN_USBD_INIT' not in meta['addrs'] and 'FN_USBD_IRQ' not in meta['addrs']
    if variant == 'dual':
        assert '双通道图像' in output and '首次测速' not in output and 'HID + USB Bulk' not in output
        defines = {arg for call in run.call_args_list for arg in call.args[0] if arg.startswith('-D')}
        assert defines == {'-DDUAL_HID=1', '-DRELEASE=1', '-DPATCH_VERSION=5'}
    assert flasher._identify_device_app_target(snapshot) == target
    assert flasher._is_verified_patch_of(snapshot, stock, target)
    assert patch.unpatch_to_stock(snapshot) == (target, stock, 'patched')
    assert flasher.main(['--dry-run', '--restore', '--input', str(path)]) == 0
    output = capsys.readouterr().out
    assert json.loads(output[output.index('{'):])['stock_sha256'] == patch.digest(stock)

    # An extra erased byte must not turn an unregistered trimmed artifact into a valid one.
    path.write_bytes(image + b'\xff')
    with pytest.raises(ValueError):
        flasher.main(['--dry-run', '--restore', '--input', str(path)])

    slots = patch.ep0_slots(snapshot, target)
    assert len(slots) == (4 if variant == 'bulk' else 2)
    for offset in [*(addr - patch.BASE for addr, _ in slots), size - 1, size]:
        broken = bytearray(snapshot)
        broken[offset] ^= 1
        broken = bytes(broken)
        assert not patch.ep0_slots(broken, target)
        assert flasher._identify_device_app_target(broken) is None
        assert not flasher._is_verified_patch_of(broken, stock, target, allow_unregistered=True)
        with pytest.raises(ValueError):
            patch.unpatch_to_stock(broken)


def test_ep0_rejects_wrong_binary_and_irrecoverable_stock(tmp_path, monkeypatch):
    target, stock = patch.check_input(patch.BACKUP.read_bytes())
    image = b'tampered'
    monkeypatch.setattr(patch, 'build', lambda *_: (image, {}))
    with pytest.raises(ValueError, match='SHA-256'):
        flasher._build_ep0(stock, target, tmp_path)
    monkeypatch.setattr(patch, 'ep0_fingerprint', lambda *_: (len(image), patch.digest(image)))
    monkeypatch.setattr(patch, 'ep0_variant', lambda *_: 'ep0')
    monkeypatch.setattr(patch, 'unpatch_to_stock', lambda _: (target, stock[:-1], 'patched'))
    with pytest.raises(ValueError, match='还原'):
        flasher._build_ep0(stock, target, tmp_path)


@pytest.mark.parametrize('variant', EXPECTED_FLAGS)
def test_post_boot_verification_rejects_the_other_variants(variant, tmp_path, monkeypatch):
    info = dict(realtime=True, flags=255)
    monkeypatch.setattr(flasher, 'probe_hid_screen', lambda: info)
    for version, flags2 in itertools.product((5, 6), range(0x3F, 0x800, 0x40)):
        info.update(patch_version=version, flags2=flags2)
        if (version, flags2) == (5 if variant else 6, EXPECTED_FLAGS[variant]):
            assert flasher.wait_and_verify_boot(0, True, tmp_path, ep0_variant=variant) == info
        else:
            with pytest.raises(RuntimeError, match='flags2'):
                flasher.wait_and_verify_boot(0, True, tmp_path, ep0_variant=variant)
    for flags2 in (0x400, 0x43E, 0xC3F):
        assert not flasher._matches_patch(dict(info, patch_version=5 if variant else 6, flags2=flags2), variant)


def test_switch_all_variants_and_roll_back_in_memory(tmp_path, monkeypatch, capsys):
    """Use real builds, backup checks, selection and readback Gate with a memory-only DFU session."""
    target, stock = patch.check_input(patch.BACKUP.read_bytes())
    boot = (patch.BACKUP.parent / 'bootloader_0000_8000.bin').read_bytes()
    cfg = (patch.BACKUP.parent / 'config_7F000_80000.bin').read_bytes()
    release, _ = patch.build(stock, 'release', tmp_path / 'initial')
    initial = release.ljust(patch.APP_SIZE, b'\xff')
    memory = bytearray(boot + initial + cfg)
    dev = SimpleNamespace(bus=1, port_numbers=(1,), address=3, iSerialNumber=1, serial_number='UB32')
    now = 0
    writes = []
    fail_erase = False

    def sleep(seconds):
        nonlocal now
        now += seconds

    def probe():
        if writes:
            assert now - writes[-1] >= 20
        app = bytes(memory[flash.BASE:flash.LIMIT])
        if app == stock:
            return dict(path='mock', model='Neos75', build=target.build_string, realtime=False,
                        proto_version=0, patch_version=0, flags=0, flags2=0)
        variant = patch.ep0_variant(app, target)
        if variant is None:
            assert app == initial
        return dict(path='mock', model='Neos75', build=target.build_string, realtime=True,
                    proto_version=2, patch_version=5 if variant else 6, flags=255, flags2=EXPECTED_FLAGS[variant])

    class MemorySession:
        def __init__(self, backend, device, plan=None, **kwargs):
            assert device is dev
            self.gate = flash.Gate(plan)

        def read(self, address, length):
            return bytes(memory[address:address + length])

        def validate(self):
            self.gate.descriptors_ok = True

        def write(self):
            nonlocal fail_erase
            assert self.gate.descriptors_ok
            plan = self.gate.plan
            for addr in plan.sectors:
                erase = struct.pack('<BI', 0x41, addr)
                self.gate.authorize(False, 1, 0, erase)
                self.gate.erase_attempted = True
                memory[addr:addr + flash.SECTOR] = b'\xff' * flash.SECTOR
                self.gate.completed(False, 1, 0, erase)
                if fail_erase:
                    fail_erase = False
                    raise OSError('模拟擦除后写入失败')
                address = struct.pack('<BI', 0x21, addr)
                self.gate.authorize(False, 1, 0, address)
                self.gate.completed(False, 1, 0, address)
                data = plan.sector(addr)
                self.gate.authorize(False, 1, 2, data)
                memory[addr:addr + flash.SECTOR] = data
                self.gate.completed(False, 1, 2, data)
            self.gate.verify(self.read(flash.BASE, len(plan.padded)))
            self.gate.authorize(False, 1, 0, b'')
            writes.append(now)

        def idle(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(flasher, 'time', SimpleNamespace(sleep=sleep, monotonic=lambda: now))
    monkeypatch.setattr(flasher, 'ensure_aula_hub_closed', lambda: None)
    monkeypatch.setattr(flasher, 'pause_service', lambda: (None, None, None))
    monkeypatch.setattr(flasher, 'probe_dfu', lambda: (None, None, None))
    in_dfu = False

    def enter(expected_path=None):
        nonlocal in_dfu
        assert expected_path == 'mock'
        in_dfu = True

    def read_hid():
        nonlocal in_dfu
        in_dfu = False
        return probe()

    monkeypatch.setattr(flasher, 'unique_screen_path', lambda: None if in_dfu else 'mock')
    monkeypatch.setattr(flasher, 'probe_hid_screen', read_hid)
    monkeypatch.setattr(flasher, 'enter_dfu_via_hid', enter)
    monkeypatch.setattr(flasher, 'find_dfu_device', lambda: (None, dev))
    monkeypatch.setattr(flasher, 'open_dfu_with_driver_help', lambda: (None, dev, MemorySession(None, dev)))
    monkeypatch.setattr(flash, 'Session', MemorySession)
    monkeypatch.setattr(patch, 'prebuilt_ready', lambda: False)
    monkeypatch.setattr(flasher, 'active_upgrade_target', lambda: None)
    resolve = Mock(wraps=flasher.resolve_patch_source)
    monkeypatch.setattr(flasher, 'resolve_patch_source', resolve)
    backup = tmp_path / 'backup'
    args = ['--backup', str(backup), '--yes']
    # Return to release after exercising each remaining pair in both directions, without --force.
    variants = []
    for i, current in enumerate(EP0_OPTIONS):
        variants.append(current)
        for other in list(EP0_OPTIONS)[i + 1:]:
            variants.extend((other, current))
        variants.append(None)
    assert set(itertools.pairwise((None, *variants))) == set(itertools.permutations(EXPECTED_FLAGS, 2))
    for count, variant in enumerate(variants, 1):
        options = [EP0_OPTIONS[variant]] if variant else []
        assert flasher.main([*options, *args]) == 0
        assert resolve.call_args.kwargs['allow_cloud_fallback'] == (variant is None)
        assert resolve.call_args.kwargs['allow_base_upgrade'] == (variant is None)
        assert len(writes) == count and probe()['flags2'] == EXPECTED_FLAGS[variant]
        assert probe()['patch_version'] == (5 if variant else 6)
        assert (backup / patch.BACKUP.name).read_bytes() == stock
        output = capsys.readouterr().out
        if variant:
            assert '60 秒' in output and '1000' in output and '自动锁定永久生效' not in output
            assert ('首次测速成功' in output) == (variant != 'dual')
            assert ('双通道图像' in output) == (variant == 'dual')
            assert ('仅用 USB Bulk' in output) == (variant == 'bulk')
            assert '旧版 V5' in output and '无需发送图像' not in output and 'V6' not in output
        else:
            assert 'V6 双通道 HID 正式版' in output and '无需发送图像' in output and '实验' not in output
            assert '60 秒' in output and '1000' in output
        assert flasher.main([*options, *args]) == 0 and len(writes) == count
        assert '无需重复刷写' in capsys.readouterr().out
    assert memory == boot + initial + cfg

    fail_erase = True
    with pytest.raises(RuntimeError, match='已自动恢复原厂'):
        flasher.main(['--ep0-bulk', *args])
    assert memory == boot + stock + cfg

    # A second PC must be able to reconstruct stock directly from a flashed experimental image.
    for variant in ('bulk', 'dual', None):
        options = [EP0_OPTIONS[variant]] if variant else []
        assert flasher.main([*options, *args]) == 0
        fresh = tmp_path / f'reconstructed_{variant}'
        assert flasher.main(['--restore', '--restore-source', 'unpatch', '--backup', str(fresh), '--yes']) == 0
        assert (fresh / patch.BACKUP.name).read_bytes() == stock
        assert memory == boot + stock + cfg
