"""Offline tests for dual-target firmware support, flash safety boundaries, and tools/patch_screen.py."""
from __future__ import annotations

import errno
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import zipfile
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

from capstone import Cs, CS_ARCH_ARM, CS_MODE_THUMB
import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / 'tools'))

import flash as dfu_flash  # noqa: E402
import make_patch as patch  # noqa: E402
import patch_screen  # noqa: E402
from emulator import Machine  # noqa: E402

_REAL_OPEN_DFU_WITH_DRIVER_HELP = patch_screen.open_dfu_with_driver_help


def _factory_boot_and_app() -> tuple[bytes, bytes, bytes]:
    bak = patch.BACKUP.parent
    return (
        (bak / 'bootloader_0000_8000.bin').read_bytes(),
        (bak / 'app_8000_7F000.bin').read_bytes(),
        (bak / 'config_7F000_80000.bin').read_bytes(),
    )


def _populate_stock_slots(image: bytearray, target: patch.Target) -> None:
    for _, addr, raw in patch._expected_patch_slots(target):
        image[addr - patch.BASE:addr - patch.BASE + 4] = bytes.fromhex(raw)
    for site, _ in patch.EP0_IRQ[target.name]:
        image[site - patch.BASE - 4:site - patch.BASE] = bytes.fromhex('bde87040')


@pytest.fixture(autouse=True)
def offline_only(monkeypatch, tmp_path):
    def reject(*args, **kwargs):
        pytest.fail('offline test attempted live USB access')

    for name in ('find_dfu_device', 'open_dfu_with_driver_help', 'probe_hid_screen', 'enter_dfu_via_hid'):
        monkeypatch.setattr(patch_screen, name, reject)
    monkeypatch.setattr(patch_screen.dfu_ops, 'windows_dfu_problem', lambda: None)
    monkeypatch.setattr(patch_screen, 'unique_screen_path', lambda: None)
    # Independent fake keyboards must not share the desktop's lock or other xdist workers' markers.
    monkeypatch.setattr(patch_screen.dfu_ops, 'default_data_dir', lambda: tmp_path / 'profile')
    if sys.platform == 'win32':
        acquire = patch_screen.dfu_ops.acquire_win_mutex
        monkeypatch.setattr(patch_screen.dfu_ops, 'acquire_win_mutex',
                            lambda name, timeout_ms: acquire(f'{name}-test-{os.getpid()}', timeout_ms))


def test_trial_flag_row_is_tolerated_while_other_bootloader_changes_fail(tmp_path: Path):
    bl, factory_bytes, cfg = _factory_boot_and_app()
    target = patch.TARGETS[0]
    bak_dir, created = patch_screen.ensure_verified_backup(tmp_path / 'bak', bl, factory_bytes, cfg, target)
    assert created is True and bak_dir == tmp_path / 'bak'

    # Normal DFU app erase sets 0x7F00..0x7F0F to 55aaaa55 + 12 zero bytes (observed hardware hash e259773e...).
    bl_trial = bytearray(bl)
    bl_trial[0x7F00:0x7F10] = dfu_flash.TRIAL_ROW_ACTIVE
    assert hashlib.sha256(bl_trial).hexdigest() == 'e259773e71e7d2cf294a6870e8f8db2050bf541b53ab2afb713af62fea24f02b'
    patch_screen.verify_bootloader_matches_backup(bytes(bl_trial), bak_dir)

    # Corrupting any byte outside 0x7F00..0x7F0F MUST fail.
    bl_bad_code = bytearray(bl)
    bl_bad_code[0x100] ^= 0x01
    with pytest.raises(ValueError, match='Bootloader'):
        patch_screen.verify_bootloader_matches_backup(bytes(bl_bad_code), bak_dir)

    # An unknown trial row value MUST fail — even if BOTH device and backup have the same unknown row!
    bl_bad_row = bytearray(bl)
    bl_bad_row[0x7F00:0x7F10] = b'\x00' * 16
    with pytest.raises(ValueError, match='Bootloader'):
        patch_screen.verify_bootloader_matches_backup(bytes(bl_bad_row), bak_dir)
    with pytest.raises(ValueError, match='trial row'):
        dfu_flash.verify_bootloader_compatible(bytes(bl_bad_row), bytes(bl_bad_row))


def test_backup_conflict_is_isolated_and_never_overwritten(tmp_path: Path):
    bl, factory_bytes, cfg = _factory_boot_and_app()
    target = patch.TARGETS[0]
    primary = tmp_path / 'backup'

    # 1. Fresh backup succeeds and re-validates on disk.
    d1, created1 = patch_screen.ensure_verified_backup(primary, bl, factory_bytes, cfg, target)
    assert d1 == primary and created1 is True
    assert (primary / 'sha256.json').is_file() and (primary / 'backup_meta.json').is_file()

    # 2. Same device/build reuses existing verified backup untouched.
    d2, created2 = patch_screen.ensure_verified_backup(primary, bl, factory_bytes, cfg, target)
    assert d2 == primary and created2 is False

    # 3. Different config, different serial, missing manifest, or JSON-array manifest MUST isolate (never crash or reuse).
    d_cfg, c_cfg = patch_screen.ensure_verified_backup(primary, bl, factory_bytes, b'\x11' * 0x1000, target)
    assert c_cfg is True and d_cfg != primary

    (primary / 'backup_meta.json').write_text('[]', encoding='utf-8')
    d_arr, c_arr = patch_screen.ensure_verified_backup(primary, bl, factory_bytes, cfg, target)
    assert c_arr is True and d_arr != primary
    t_ver, b_ver, a_ver, c_ver = patch_screen.verify_backup_dir(
        d_arr, expected_bootloader=bl, expected_config_sha=patch_screen.digest(cfg), require_manifest=True
    )
    assert t_ver.name == target.name and b_ver == bl and a_ver == factory_bytes and c_ver == cfg

    # Empty `{}` sha256.json or missing manifests MUST fail require_manifest=True.
    legacy = tmp_path / 'legacy'
    legacy.mkdir()
    (legacy / 'bootloader_0000_8000.bin').write_bytes(bl)
    (legacy / 'app_8000_7F000.bin').write_bytes(factory_bytes)
    (legacy / 'config_7F000_80000.bin').write_bytes(cfg)
    d_leg, c_leg = patch_screen.ensure_verified_backup(legacy, bl, factory_bytes, cfg, target)
    assert c_leg is True and d_leg != legacy
    (legacy / 'sha256.json').write_text('{}', encoding='utf-8')
    with pytest.raises(ValueError, match='缺少'):
        patch_screen.verify_backup_dir(legacy, require_manifest=True)


@pytest.fixture
def serial_backup(tmp_path: Path) -> Path:
    boot, app, config = _factory_boot_and_app()
    backup, _ = patch_screen.ensure_verified_backup(
        tmp_path / 'backup', boot, app, config, patch.TARGETS[0], device_serial='SN-42'
    )
    return backup


def test_serial_bound_backup_requires_metadata_in_strict_mode(serial_backup: Path):
    def verify(require_manifest: bool):
        return patch_screen.verify_backup_dir(
            serial_backup, expected_serial='SN-42', require_manifest=require_manifest
        )

    expected = verify(True)
    (serial_backup / 'backup_meta.json').unlink()  # sha256.json is still complete.
    with pytest.raises(ValueError, match='backup_meta.json'):
        verify(True)
    assert verify(False) == expected


@pytest.mark.parametrize('require_manifest', [False, True])
@pytest.mark.parametrize('fields', [
    {}, {'device_serial': ''}, {'device_serial': None}, {'device_serial': 42}, {'device_serial': 'sn-42'},
], ids=['missing', 'empty', 'null', 'number', 'mismatch'])
def test_serial_bound_backup_rejects_invalid_serial(serial_backup: Path, fields: dict, require_manifest: bool):
    path = serial_backup / 'backup_meta.json'
    meta = json.loads(path.read_text(encoding='utf-8'))
    del meta['device_serial']
    meta.update(fields)
    path.write_text(json.dumps(meta), encoding='utf-8')
    with pytest.raises(ValueError, match='序列号'):
        patch_screen.verify_backup_dir(serial_backup, expected_serial='SN-42', require_manifest=require_manifest)


def test_pause_service_aborts_when_live_service_is_unresponsive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from neos75screen.service.client import Client, ServiceUnavailable
    from neos75screen.service.paths import discovery_file

    monkeypatch.setenv('NEOS75_HOME', str(tmp_path))
    pid = os.getpid()
    discovery_file().write_text(json.dumps({'pid': pid}), encoding='utf-8')
    discover = Mock(side_effect=ServiceUnavailable('offline test'))
    monkeypatch.setattr(Client, 'discover', discover)

    with pytest.raises(RuntimeError, match=f'PID {pid}'):
        patch_screen.pause_service()
    discover.assert_called_once_with(timeout=20.0)


def test_flash_lock_failure_leaves_service_running(tmp_path, monkeypatch):
    pause = Mock()
    monkeypatch.setattr(patch_screen, 'ensure_aula_hub_closed', lambda: None)
    monkeypatch.setattr(patch_screen, 'pause_service', pause)
    monkeypatch.setattr(patch_screen.dfu_ops.FlashMutex, 'acquire', Mock(side_effect=PermissionError('lock denied')))
    with pytest.raises(PermissionError, match='lock denied'):
        patch_screen.main(['--restore', '--backup', str(tmp_path)])
    pause.assert_not_called()


def test_resolve_stock_source_strict_patch_integrity_and_bootloader_binding(tmp_path: Path):
    bl, factory_bytes, cfg = _factory_boot_and_app()
    bak_dir = tmp_path / 'bak'

    # 1. Genuine stock app + known factory bootloader is detected directly.
    target, padded, is_stock = patch_screen.resolve_stock_source(factory_bytes, bl, bak_dir)
    assert target.name == 'factory_20260906_2318' and is_stock is True and padded == factory_bytes
    patch_screen.ensure_verified_backup(bak_dir, bl, factory_bytes, cfg, target)

    # 2. Genuine built release patch IS accepted (including when bootloader has trial flag set).
    patched_img, _ = patch.build(factory_bytes, 'release', tmp_path / 'built')
    patched_full = patched_img + b'\xff' * (patch.APP_SIZE - len(patched_img))
    bl_trial = bytearray(bl)
    bl_trial[0x7F00:0x7F10] = dfu_flash.TRIAL_ROW_ACTIVE
    t2, p2, is_stock2 = patch_screen.resolve_stock_source(patched_full, bytes(bl_trial), bak_dir)
    assert t2.name == 'factory_20260906_2318' and is_stock2 is False and p2 == factory_bytes

    # 3. Corrupted runtime code inside an otherwise-patched image MUST be rejected!
    corrupted_runtime = bytearray(patched_full)
    corrupted_runtime[patch.CODE - patch.BASE + 16] ^= 0xFF
    with pytest.raises(ValueError, match='官方补丁镜像'):
        patch_screen.resolve_stock_source(bytes(corrupted_runtime), bl, bak_dir)

    # 4. Mismatched bootloader OR unknown bootloader (even if matching backup) MUST be rejected.
    bad_bl = bytearray(bl)
    bad_bl[0x200] ^= 0xFF
    with pytest.raises(ValueError, match='Bootloader'):
        patch_screen.resolve_stock_source(patched_full, bytes(bad_bl), bak_dir)

    unk_dir = tmp_path / 'unk_bak'
    patch_screen.ensure_verified_backup(unk_dir, bytes(bad_bl), factory_bytes, cfg, target)
    with pytest.raises(ValueError, match='已验证列表'):
        patch_screen.resolve_stock_source(patched_full, bytes(bad_bl), unk_dir)


def test_pre_erase_error_triggers_zero_rollback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """If Session.write() fails during pre-erase idle(), erase_attempted is False and NO rollback occurs."""
    bl, factory_bytes, _ = _factory_boot_and_app()
    patched_img, _ = patch.build(factory_bytes, 'release', tmp_path / 'built')
    created_sessions: list[object] = []

    class FakeSession:
        def __init__(self, backend, dev, plan=None, *, require_configured=False):
            self.gate = dfu_flash.Gate(plan)
            self.closed = False
            created_sessions.append(self)

        def validate(self):
            self.gate.descriptors_ok = True

        def idle(self):
            pass

        def write(self):
            # Simulate failure in pre-erase idle() before any 0x41 erase hits USB backend.
            raise RuntimeError('simulated pre-erase status failure')

        def close(self):
            self.closed = True

    monkeypatch.setattr(dfu_flash, 'Session', FakeSession)
    dev = SimpleNamespace(idVendor=0x5542, idProduct=0x1000, bus=1, port_numbers=(2,), address=5, iSerialNumber=0)
    with pytest.raises(RuntimeError, match='simulated pre-erase status failure'):
        patch_screen.write_image_with_recovery(object(), dev, patched_img, factory_bytes, bl, tmp_path)
    # Only the initial session was created; ZERO rollback sessions or writes!
    assert len(created_sessions) == 1 and created_sessions[0].closed is True


def test_post_verify_manifest_error_does_not_rollback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """If full readback already passed and error occurred only during DFU exit/manifest, do NOT roll back."""
    bl, factory_bytes, _ = _factory_boot_and_app()
    patched_img, _ = patch.build(factory_bytes, 'release', tmp_path / 'built')
    created_sessions: list[object] = []

    class FakeSession:
        def __init__(self, backend, dev, plan=None, *, require_configured=False):
            self.gate = dfu_flash.Gate(plan)
            self.closed = False
            created_sessions.append(self)

        def validate(self):
            self.gate.descriptors_ok = True

        def idle(self):
            pass

        def write(self):
            self.gate.erase_attempted = True
            self.gate.verified = True
            self.gate.manifest_attempted = True
            raise RuntimeError('USB disconnect during reboot manifestation')

        def close(self):
            self.closed = True

    monkeypatch.setattr(dfu_flash, 'Session', FakeSession)
    dev = SimpleNamespace(idVendor=0x5542, idProduct=0x1000, bus=1, port_numbers=(2,), address=5, iSerialNumber=0)
    outcome = patch_screen.write_image_with_recovery(object(), dev, patched_img, factory_bytes, bl, tmp_path)
    assert outcome.reboot_triggered is True and outcome.manifest_warning
    assert len(created_sessions) == 1 and created_sessions[0].closed is True


def test_post_verify_idle_and_same_session_rollback_manifest_never_re_erase(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Once readback verified=True, neither post-verify idle() failure nor rollback manifestation failure re-erases."""
    bl, factory_bytes, _ = _factory_boot_and_app()
    patched_img, _ = patch.build(factory_bytes, 'release', tmp_path / 'built')
    created_sessions: list[object] = []

    # Case 1: Initial write verified=True, fails in post-verify idle() before manifest_attempted -> ZERO rollback.
    class PostVerifyIdleFailSession:
        def __init__(self, backend, dev, plan=None, *, require_configured=False):
            self.gate = dfu_flash.Gate(plan)
            self.closed = False
            created_sessions.append(self)

        def validate(self):
            self.gate.descriptors_ok = True

        def idle(self):
            pass

        def write(self):
            self.gate.erase_attempted = True
            self.gate.verified = True
            self.gate.manifest_attempted = False
            raise RuntimeError('post-verify idle status timeout')

        def close(self):
            self.closed = True

    monkeypatch.setattr(dfu_flash, 'Session', PostVerifyIdleFailSession)
    dev = SimpleNamespace(idVendor=0x5542, idProduct=0x1000, bus=1, port_numbers=(2,), address=5, iSerialNumber=0)
    with pytest.raises(RuntimeError, match='未执行擦除或回滚'):
        patch_screen.write_image_with_recovery(object(), dev, patched_img, factory_bytes, bl, tmp_path)
    assert len(created_sessions) == 1 and created_sessions[0].closed is True

    # Case 2: Initial write fails mid-erase -> same-session rollback passes readback (verified=True) then fails on manifest
    # -> MUST NOT reopen and write stock a second time!
    created_sessions.clear()
    reopen_called = False

    class SameSessionRollbackVerified:
        def __init__(self, backend, dev, plan=None, *, require_configured=False):
            self.gate = dfu_flash.Gate(plan)
            self.writes = 0
            self.closed = False
            created_sessions.append(self)

        def validate(self):
            self.gate.descriptors_ok = True

        def idle(self):
            pass

        def read(self, addr, length):
            assert addr == 0 and length == dfu_flash.BASE
            return bl

        def write(self):
            self.writes += 1
            if self.writes == 1:
                self.gate.erase_attempted = True
                raise RuntimeError('mid-flash transfer error')
            self.gate.erase_attempted = True
            self.gate.verified = True
            self.gate.manifest_attempted = True
            raise RuntimeError('manifest disconnect during reboot')

        def close(self):
            self.closed = True

    def fail_if_reopened():
        nonlocal reopen_called
        reopen_called = True
        raise AssertionError('must not reopen when same-session rollback already verified readback')

    monkeypatch.setattr(dfu_flash, 'Session', SameSessionRollbackVerified)
    monkeypatch.setattr(patch_screen, 'find_dfu_device', fail_if_reopened)
    with pytest.raises(RuntimeError, match='已自动恢复原厂固件'):
        patch_screen.write_image_with_recovery(object(), dev, patched_img, factory_bytes, bl, tmp_path)
    assert reopen_called is False and len(created_sessions) == 1 and created_sessions[0].writes == 2


def test_rollback_identity_and_driver_error_classification():
    # Generic shared serial 'UB32' on DIFFERENT physical ports MUST be rejected!
    orig = {'serial': 'UB32', 'bus': 1, 'ports': (2, 3), 'address': 7}
    patch_screen._check_dfu_identity(orig, {'serial': 'UB32', 'bus': 1, 'ports': (2, 3), 'address': 9})
    with pytest.raises(RuntimeError, match='物理端口位置已变化'):
        patch_screen._check_dfu_identity(orig, {'serial': 'UB32', 'bus': 1, 'ports': (2, 4), 'address': 7})
    # Missing physical port_numbers MUST be rejected even if bus+address match.
    with pytest.raises(RuntimeError, match='物理 USB 端口链'):
        patch_screen._check_dfu_identity(
            {'serial': 'UB32', 'bus': 1, 'ports': None, 'address': 7},
            {'serial': 'UB32', 'bus': 1, 'ports': None, 'address': 7},
        )
    # Tight driver open error classification: generic I/O / EIO containing 'open' must NOT trigger Zadig.
    classify = patch_screen.dfu_ops.classify_dfu_open_error
    eio = OSError(errno.EIO, 'failed to open stream: input/output error')
    assert classify(eio, 'win32')[0] == 'other'
    assert classify(OSError('generic pipe error'), 'win32')[0] == 'other'
    assert classify(NotImplementedError('Operation not supported'), 'win32')[0] == 'driver_missing'
    assert classify(OSError(errno.EACCES, 'Access denied'), 'win32')[0] == 'access'


def test_build_publishes_su_and_works_with_relative_outdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    factory_bytes = patch.BACKUP.read_bytes()
    monkeypatch.chdir(tmp_path)
    rel_out = Path('rel_build_dir')
    image, meta = patch.build(factory_bytes, 'release', rel_out)
    out_full = tmp_path / rel_out
    assert (out_full / 'neos75_rt_release.bin').read_bytes() == image
    assert (out_full / 'rt_release.elf-runtime.su').is_file()
    assert meta['sha256'] == patch.TARGETS[0].approved_release_sha256
    assert not list(out_full.glob('.work_*'))
    assert not list(out_full.glob('*.tmp'))


def _call_addr(m: Machine, addr: int, *args: int, limit: int = 3_000_000) -> int:
    from unicorn.arm_const import UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3, UC_ARM_REG_SP
    for reg, value in zip((UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3), args):
        m.uc.reg_write(reg, value)
    m.uc.reg_write(UC_ARM_REG_SP, 0x2000f000)
    m.uc.reg_write(UC_ARM_REG_LR, 0x7e001)
    m.uc.emu_start(addr | 1, 0, count=limit)
    assert m.uc.reg_read(UC_ARM_REG_PC) == 0x7e000, f'0x{addr:x} exceeded instruction limit'
    assert m.uc.reg_read(UC_ARM_REG_SP) == 0x2000f000, f'0x{addr:x} unbalanced stack'
    return m.uc.reg_read(UC_ARM_REG_R0)


def test_factory_hook_entry_execution_in_unicorn(tmp_path: Path):
    """Execute directly from patched hook site addresses (not only symbol table) to verify trampoline wiring."""
    factory_bytes = patch.BACKUP.read_bytes()
    out = tmp_path / 'build_factory'
    image, _ = patch.build(factory_bytes, 'release', out)
    m = Machine('release', build_dir=out)
    # 1. Verify actual hook branch at usb hook 0x1cd9c jumps into rt_usb -> real stock_usb trampoline -> returns to 0x1cda0.
    usb_hook, gui_hook = 0x1cd9c, 0x3423c
    m.stubs.pop(m.symbols['stock_usb'], None)
    m.stubs.pop(m.symbols['stock_poll'], None)
    m.allowed_exec.update({usb_hook, usb_hook + 4, gui_hook, gui_hook + 4, gui_hook + 6})
    # Intercept trampoline return at usb_hook+4 (original push.w {r4-r8, lr} -> pop {r4-r8, pc})
    # and gui_hook+4 (original push {r4-r7, lr}; sub sp, #4 -> add sp, #4; pop {r4-r7, pc}).
    m.uc.mem_write(usb_hook + 4, bytes.fromhex('bde8f081'))
    m.uc.mem_write(gui_hook + 4, bytes.fromhex('01b0f0bd'))
    # Non-realtime report in packet buffer must fall through rt_usb -> stock_usb trampoline -> usb_hook+4.
    m.uc.mem_write(0x2000e000, b'\x11\x01' + b'\x00' * 62)
    reached: list[int] = []
    from unicorn import UC_HOOK_CODE
    h = m.uc.hook_add(UC_HOOK_CODE, lambda uc, addr, sz, u: reached.append(addr), begin=usb_hook + 4, end=usb_hook + 4)
    try:
        _call_addr(m, usb_hook, 0, 0x2000e000, 64)
    finally:
        m.uc.hook_del(h)
    assert reached == [usb_hook + 4]
    # 2. Send a real A5 3B 01 HELLO directly through usb_hook (0x1cd9c) + gui_hook (0x3423c)!
    p = bytearray([0xa5, 0x3b, 0, 2, 0, 1])
    p.append(sum(p[1:]) % 256 ^ 255)
    m.uc.mem_write(0x2000e000, bytes(p).ljust(64, b'\x00'))
    m.sent.clear()
    _call_addr(m, usb_hook, 0, 0x2000e000, 64)
    _call_addr(m, gui_hook, 0)
    assert len(m.sent) == 1 and m.sent[0][5:10] == bytes([1, ord('N'), ord('S'), 2, patch.PATCH_VERSION]) and m.sent[0][25] == 255
    assert struct.unpack_from('<I', m.sent[0], 28)[0] == patch.RELEASE_FLAGS2 == 0x43F
    # 3. Verify init_table slot points directly to rt_init | 1.
    assert struct.unpack_from('<I', image, 0x48248 - patch.BASE)[0] == (m.symbols['rt_init'] | 1)


def test_cloud_target_independent_metadata_and_call_decoding():
    """Independently verify cloud_20260906_2047 call/init_table instruction decoding without external .bin."""
    targets = {t.name: t for t in patch.TARGETS}
    assert set(targets) == {'factory_20260906_2318', 'cloud_20260906_2047', 'beta_20261111_0021'}
    cloud = targets['cloud_20260906_2047']
    assert cloud.approved_release_sha256 == '25a9770826a9b505417cc295d4d74eb8f10ea4652480d00d9624c7ed9aca516b'
    assert (282572, 'c540774dd72b372b0c28ee446f70e9da9b2bab15483c720ba9269bf514a477eb') in cloud.known_patch_images
    cs = Cs(CS_ARCH_ARM, CS_MODE_THUMB)

    assert struct.unpack('<I', bytes.fromhex(cloud.init_table[1]))[0] == (0x2df34 | 1)
    expected_bl_targets = {
        'heap_reserve_call': (0x2649e, 0x2c7d4),
        'static_save_call': (0x11ab2, 0x17a38),
        'status_save_call': (0x335e0, 0x179f4),
        'key_gui_call': (0x1d204, 0x1d030),
    }
    for name, addr, raw_hex, _ in cloud.calls:
        exp_addr, exp_target = expected_bl_targets[name]
        assert addr == exp_addr
        ins = list(cs.disasm(bytes.fromhex(raw_hex), addr))
        assert len(ins) == 1 and ins[0].mnemonic == 'bl'
        assert int(ins[0].op_str.lstrip('#'), 16) == exp_target


def test_cloud_target_build_and_hook_entry_execution_if_present(tmp_path: Path):
    cloud_bin = REPO / 'firmware' / '.tmp' / 'cloud420.bin'
    if not cloud_bin.is_file():
        pytest.skip('cloud420.bin not present locally')
    raw = cloud_bin.read_bytes()
    target, padded = patch.check_input(raw)
    assert target.name == 'cloud_20260906_2047' and len(padded) == patch.APP_SIZE
    out = tmp_path / 'build_cloud'
    image, meta = patch.build(raw, 'release', out)
    assert hashlib.sha256(image).hexdigest() == target.approved_release_sha256 == meta['sha256']

    m = Machine('release', build_dir=out)
    assert struct.unpack_from('<I', image, 0x47f9c - patch.BASE)[0] == (m.symbols['rt_init'] | 1)
    # Execute directly from cloud usb hook site 0x1cd38 and gui_timer hook site 0x34080 (real trampolines).
    usb_hook, gui_hook = 0x1cd38, 0x34080
    m.stubs.pop(m.symbols['stock_usb'], None)
    m.stubs.pop(m.symbols['stock_poll'], None)
    m.allowed_exec.update({usb_hook, usb_hook + 4, gui_hook, gui_hook + 4, gui_hook + 6})
    m.uc.mem_write(usb_hook + 4, bytes.fromhex('bde8f081'))
    m.uc.mem_write(gui_hook + 4, bytes.fromhex('01b0f0bd'))
    m.uc.mem_write(0x20004485, b'\x05')
    p = bytearray([0xa5, 0x3b, 0, 2, 0, 1])
    p.append(sum(p[1:]) % 256 ^ 255)
    m.uc.mem_write(0x2000e000, bytes(p).ljust(64, b'\x00'))
    _call_addr(m, usb_hook, 0, 0x2000e000, 64)
    _call_addr(m, gui_hook, 0)
    hello = m.sent.pop()
    assert hello[5:10] == bytes([1, ord('N'), ord('S'), 2, patch.PATCH_VERSION]) and hello[25] == 255
    assert struct.unpack_from('<I', hello, 28)[0] == patch.RELEASE_FLAGS2
    m.control(2)
    assert m.state().active == 1 and 0x2b068 in m.calls
    m.calls.clear()
    m.set('gui_ticks', 999)
    m.advance(60000)
    assert m.state().confirmed == 1 and 0x2df34 in m.calls


def test_beta_20261111_independent_metadata_and_call_decoding():
    """Independently verify beta_20261111_0021 call/init_table decoding, code_addr, alt stripped DFU, and anim3 offsets."""
    beta = patch.target_by_name('beta_20261111_0021')
    assert beta.code_addr == 0x68800
    assert beta.content_end == 0x687dc and beta.alt_content_end == 0x687cc
    assert beta.approved_release_sha256 == '8a88567a52c8924825e5d76178cf49c133af57b156361bbefe87de4b1984bc02'
    assert beta.alt_approved_release_sha256 == '078214ca8b6266c3bf45f241f8348cfb2793d49ef2a0e21034174945b902f002'
    assert (404764, 'a005471d1a8a464b2ed71db312f942196d9108969919d9b12282becd5467a79c') in beta.known_patch_images
    assert (404764, '8f5b88f15e26d02c07403ff8063978baeef50ffc3fa3e41d9671dc0b9e4e9ad1') in beta.known_patch_images
    assert beta.addrs['OFF_ANIM3_SCR'] == 0xdc and beta.addrs['OFF_ANIM3_TMR'] == 0xfc
    assert beta.addrs['FN_A5_ROUTE'] == 0x10164
    assert len(beta.hooks) == 8 and len(beta.calls) == 4
    cs = Cs(CS_ARCH_ARM, CS_MODE_THUMB)

    assert struct.unpack('<I', bytes.fromhex(beta.init_table[1]))[0] == (0x2e694 | 1)
    expected_bl_targets = {
        'heap_reserve_call': (0x26aa6, 0x2cf10),
        'status_save_call': (0x34520, 0x17d0c),
        'key_gui_call': (0x1d612, 0x1d3f4),
        'a5_route_call': (0x4029e, 0x10164),
    }
    for name, addr, raw_hex, _ in beta.calls:
        exp_addr, exp_target = expected_bl_targets[name]
        assert addr == exp_addr
        ins = list(cs.disasm(bytes.fromhex(raw_hex), addr))
        assert len(ins) == 1 and ins[0].mnemonic == 'bl'
        assert int(ins[0].op_str.lstrip('#'), 16) == exp_target


def test_beta_20261111_unpatch_and_verified_patch_at_0x68800(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
    """Verify per-target code_addr=0x68800 for unpatch_to_stock, _is_verified_patch_of, and cross-target backup upgrades."""
    bl, factory_bytes, cfg = _factory_boot_and_app()
    orig_beta = patch.target_by_name('beta_20261111_0021')

    # Synthetic beta stock image: full (with 16-byte DFU suffix at 0x687cc..0x687dc) AND dfu-util stripped!
    syn_stripped = bytearray(b'\xff' * patch.APP_SIZE)
    struct.pack_into('<II', syn_stripped, 0, 0x2000d200, 0x81bd)
    _populate_stock_slots(syn_stripped, orig_beta)
    syn_stripped_bytes = bytes(syn_stripped)

    syn_stock = bytearray(syn_stripped_bytes)
    syn_stock[0x687cc - patch.BASE:0x687dc - patch.BASE] = bytes.fromhex('ffff00104255000155464410ff61ab87')
    syn_stock_bytes = bytes(syn_stock)

    prebuilt = tmp_path / 'prebuilt'
    patch.build_prebuilt_bundle(prebuilt)
    code, patches_list, _manifest = patch.load_prebuilt(orig_beta, prebuilt)
    assert code is not None

    def _apply_syn(stock_img: bytes) -> tuple[bytes, bytes]:
        out = bytearray(stock_img[:orig_beta.code_addr - patch.BASE] + code)
        for entry in patches_list:
            addr = int(entry['address'], 16)
            out[addr - patch.BASE:addr - patch.BASE + 4] = bytes.fromhex(entry['new'])
        b_out = bytes(out)
        return b_out, b_out.ljust(patch.APP_SIZE, b'\xff')

    patched_bytes, patched_full = _apply_syn(syn_stock_bytes)
    stripped_patched_bytes, stripped_patched_full = _apply_syn(syn_stripped_bytes)

    syn_beta = replace(
        orig_beta,
        sha256=patch.digest(syn_stock_bytes),
        raw_sha256=patch.digest(syn_stock_bytes[:orig_beta.content_end - patch.BASE]),
        approved_release_sha256=patch.digest(patched_bytes),
        alt_stock_sha256=patch.digest(syn_stripped_bytes),
        alt_content_end=0x687cc,
        alt_approved_release_sha256=patch.digest(stripped_patched_bytes),
        known_patch_images=(
            (len(patched_bytes), patch.digest(patched_bytes)),
            (len(stripped_patched_bytes), patch.digest(stripped_patched_bytes)),
        ),
    )
    monkeypatch.setattr(patch, 'TARGETS', (patch.TARGETS[0], patch.TARGETS[1], syn_beta))

    # 1. unpatch_to_stock recovers BOTH full-DFU-suffix AND dfu-util-stripped stock from 0x68800, and rejects gap corruption.
    assert patch.unpatch_to_stock(patched_full) == (syn_beta, syn_stock_bytes, 'patched')
    assert patch.unpatch_to_stock(stripped_patched_full) == (syn_beta, syn_stripped_bytes, 'patched')
    # Also verify _build_restore_image handles BOTH stock variants cleanly!
    assert patch_screen._build_restore_image(syn_stripped_bytes, stripped_patched_full, syn_beta)
    assert patch_screen._build_restore_image(syn_stock_bytes, patched_full, syn_beta)
    bad_gap = bytearray(patched_full)
    bad_gap[syn_beta.content_end - patch.BASE] = 0x00
    with pytest.raises(ValueError):
        patch.unpatch_to_stock(bytes(bad_gap))

    # 2. _is_verified_patch_of checks up to target.code_addr (0x68800), NOT factory CODE (0x4ab00)!
    assert patch_screen._is_verified_patch_of(patched_full, syn_stock_bytes, syn_beta) is True
    corrupt_high = bytearray(patched_full)
    corrupt_high[0x50000 - patch.BASE] ^= 0x01  # between 0x4ab00 and 0x68800!
    assert patch_screen._is_verified_patch_of(bytes(corrupt_high), syn_stock_bytes, syn_beta) is False

    # 3. If user's default backup_dir still holds an older Sep 6 factory backup, upgrading a patched beta
    #    device MUST succeed without falsely rejecting against the old Sep 6 backup!
    bak_dir = tmp_path / 'bak'
    patch_screen.ensure_verified_backup(bak_dir, bl, factory_bytes, cfg, patch.TARGETS[0], device_serial='SN1')
    res_t, res_stock, is_stock = patch_screen.resolve_stock_source(patched_full, bl, bak_dir)
    assert res_t.name == 'beta_20261111_0021' and res_stock == syn_stock_bytes and is_stock is False

    # 4. An otherwise valid release built from the other DFU suffix is not interchangeable.
    monkeypatch.setattr(patch_screen, 'REPO', tmp_path)
    monkeypatch.setattr(patch, 'prebuilt_ready', lambda: False)
    capsys.readouterr()
    for stock, expected, wrong in ((syn_stock_bytes, patched_bytes, stripped_patched_bytes),
                                   (syn_stripped_bytes, stripped_patched_bytes, patched_bytes)):
        source = tmp_path / 'synthetic.bin'
        source.write_bytes(stock)
        assert patch_screen.main(['--dry-run', '--input', str(source)]) == 0
        out = capsys.readouterr().out
        plan = json.loads(out[out.index('{'):])
        assert plan['approved_sha256'] == plan['patched_sha256'] == patch.digest(expected)
        monkeypatch.setattr(patch, 'apply_prebuilt', lambda *_: (wrong, {}))
        with pytest.raises(ValueError, match='SHA-256'):
            patch_screen._build_release(stock, syn_beta, tmp_path, use_prebuilt=True, allow_unapproved=False)


def test_seamless_cdn_base_upgrade_for_old_stock_and_patched_users(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Once OFFICIAL_UPGRADE_TARGET + cdn_url are enabled, Sep 6 users (stock or patched v4) seamlessly upgrade while keeping their Sep 6 backup."""
    monkeypatch.setenv('NEOS75_HOME', str(tmp_path / 'home'))
    bl, factory_bytes, cfg = _factory_boot_and_app()
    orig_factory = patch.TARGETS[0]
    orig_beta = patch.target_by_name('beta_20261111_0021')

    # Default state: OFFICIAL_UPGRADE_TARGET is None -> inactive.
    assert patch_screen.active_upgrade_target() is None

    # Synthetic beta raw + padded image served from mock official CDN.
    syn_raw = bytearray(b'\xaa' * (orig_beta.content_end - patch.BASE))
    struct.pack_into('<II', syn_raw, 0, 0x2000d200, 0x81bd)
    _populate_stock_slots(syn_raw, orig_beta)
    syn_raw_bytes = bytes(syn_raw)
    syn_padded = syn_raw_bytes.ljust(patch.APP_SIZE, b'\xff')

    cdn_beta = replace(
        orig_beta,
        sha256=patch.digest(syn_padded),
        raw_sha256=patch.digest(syn_raw_bytes),
        cdn_url='https://hubapi.aulacn.com/user/BIN/getFile/999',
    )
    monkeypatch.setattr(patch, 'TARGETS', (orig_factory, patch.TARGETS[1], cdn_beta))
    monkeypatch.setattr(patch_screen, 'OFFICIAL_UPGRADE_TARGET', 'beta_20261111_0021')
    assert patch_screen.active_upgrade_target() == cdn_beta

    class FakeResp(io.BytesIO):
        def __init__(self, data: bytes):
            super().__init__(data)
            self.headers = {'Content-Length': str(len(data))}
        def __enter__(self): return self
        def __exit__(self, *a): pass

    fetched_urls: list[str] = []

    def fake_urlopen(req, timeout=30):
        fetched_urls.append(req.full_url)
        return FakeResp(syn_raw_bytes)

    monkeypatch.setattr(patch_screen.urllib.request, 'urlopen', fake_urlopen)

    # 1. Old Sep 6 STOCK user -> archives original Sep 6 factory backup as rollback, downloads verified CDN beta as build base.
    bak_stock = tmp_path / 'bak_stock'
    src_stock = patch_screen.resolve_patch_source(factory_bytes, bl, cfg, bak_stock, dev_serial='SN1')
    assert src_stock.source_kind == 'official_base_upgrade'
    assert src_stock.target.name == 'beta_20261111_0021'
    assert src_stock.build_stock_app == syn_padded
    assert src_stock.rollback_stock_app == factory_bytes
    assert (bak_stock / 'app_8000_7F000.bin').read_bytes() == factory_bytes
    assert fetched_urls == ['https://hubapi.aulacn.com/user/BIN/getFile/999']

    # 2. Old Sep 6 ALREADY-PATCHED v4 user -> also upgrades seamlessly to CDN beta (using cached download!), preserving Sep 6 rollback!
    patched_fac, _ = patch.build(factory_bytes, 'release', tmp_path / 'fac_v4')
    patched_fac_full = patched_fac.ljust(patch.APP_SIZE, b'\xff')
    bak_patched = tmp_path / 'bak_patched'
    src_patched = patch_screen.resolve_patch_source(
        patched_fac_full, bl, cfg, bak_patched, dev_serial='SN1', hid_was_realtime=True,
    )
    assert src_patched.source_kind == 'official_base_upgrade'
    assert src_patched.target.name == 'beta_20261111_0021'
    assert src_patched.build_stock_app == syn_padded
    assert src_patched.rollback_stock_app == factory_bytes
    assert len(fetched_urls) == 1  # hit local SHA-verified cache!

    # 3. Unknown Bootloader MUST block CDN base upgrade even with allow_unknown_bootloader=True!
    bad_bl = bytearray(bl)
    bad_bl[0x200] ^= 0xFF
    with pytest.raises(ValueError, match='已验证列表'):
        patch_screen.resolve_patch_source(
            factory_bytes, bytes(bad_bl), cfg, tmp_path / 'bak_bad_bl', allow_unknown_bootloader=True,
        )

    # 4. An active upgrade target overrides an otherwise current patch on an older stock base.
    monkeypatch.setattr(patch_screen, 'DEFAULT_BACKUP_DIR', tmp_path / 'bak_gate')
    monkeypatch.setattr(patch_screen, 'ensure_aula_hub_closed', lambda: None)
    monkeypatch.setattr(patch_screen, 'ensure_toolchain_ready', lambda: None)
    monkeypatch.setattr(patch_screen, 'pause_service', lambda: (None, None, None))
    monkeypatch.setattr(patch_screen, 'resume_service', lambda *_: None)
    monkeypatch.setattr(patch_screen, 'find_dfu_device', lambda: (None, None))
    monkeypatch.setattr(patch_screen.GuiBridge, '_read_loop', lambda self: None)
    entered: list[str] = []
    monkeypatch.setattr(patch_screen, 'enter_dfu_via_hid', lambda expected_path=None: (entered.append('dfu'), (_ for _ in ()).throw(RuntimeError('reached_dfu'))))

    # Sep 6 V6 -> must NOT skip as already_latest!
    monkeypatch.setattr(patch_screen, 'probe_hid_screen', lambda: dict(
        model='Neos75', build=orig_factory.build_string, realtime=True,
        flags=255, flags2=patch.RELEASE_FLAGS2, proto_version=2, patch_version=patch.PATCH_VERSION, path='p0',
    ))
    out_old = io.StringIO()
    monkeypatch.setattr(sys, 'stdout', out_old)
    assert patch_screen.main(['--gui-json']) == 1 and entered == ['dfu']

    # Already on Nov 11 V6 -> skips cleanly as already_latest!
    entered.clear()
    monkeypatch.setattr(patch_screen, 'probe_hid_screen', lambda: dict(
        model='Neos75', build=cdn_beta.build_string, realtime=True,
        flags=255, flags2=patch.RELEASE_FLAGS2, proto_version=2, patch_version=patch.PATCH_VERSION, path='p0',
    ))
    out_new = io.StringIO()
    monkeypatch.setattr(sys, 'stdout', out_new)
    assert patch_screen.main(['--gui-json']) == 0
    assert json.loads(out_new.getvalue().splitlines()[-1])['mode'] == 'already_latest' and entered == []

    # 5. --probe-json exposes upgrade_target, label, and cdn_ready!
    out_probe = io.StringIO()
    monkeypatch.setattr(sys, 'stdout', out_probe)
    monkeypatch.setattr(patch_screen, '_aula_hub_running', lambda: False)
    assert patch_screen.main(['--probe-json', '--backup', str(bak_stock)]) == 0
    probe = json.loads(out_probe.getvalue())
    assert probe['upgrade_target'] == {
        'name': 'beta_20261111_0021',
        'label': '2026-11 内测版',
        'build_string': cdn_beta.build_string,
    }
    by_name = {t['name']: t for t in probe['supported_targets']}
    assert by_name['beta_20261111_0021']['label'] == '2026-11 内测版'
    assert by_name['beta_20261111_0021']['cdn_ready'] is True
    assert by_name['beta_20261111_0021']['ui_pack'] == 'ui_20261111'
    assert by_name['beta_20261111_0021']['ui_cdn_ready'] is False
    assert by_name['factory_20260906_2318']['cdn_ready'] is False
    assert by_name['factory_20260906_2318']['ui_pack'] == 'ui_20260615'
    assert by_name['factory_20260906_2318']['ui_cdn_ready'] is True


def test_resolve_external_ui_plan_skip_local_mismatch_and_cdn(tmp_path: Path, monkeypatch):
    import zlib
    import dataclasses

    def _build_ui(banner: str, body: bytes) -> bytes:
        hdr = bytearray(0x174)
        hdr[:len(banner)] = banner.encode('ascii')
        struct.pack_into('<I', hdr, 0x40, 1)
        struct.pack_into('<III', hdr, 0x44, 0, 0x174, len(body))
        hdr[0x50:0x50 + 27] = b'/mergeFontHeaderBinFile.bin'
        payload = bytes(hdr) + body
        head = struct.pack('<HHHH3sB', 0xFFFF, 0x1000, 0x5542, 0x0100, b'UFD', 16)
        crc = (zlib.crc32(payload + head) ^ 0xFFFFFFFF) & 0xFFFFFFFF
        return payload + head + struct.pack('<I', crc)

    raw_a = _build_ui('LVGL ALL BIN VER NEOS 480*360       V1.0.1 2026-11-11 22:29:50', b'\x11' * 64)
    raw_b = _build_ui('LVGL ALL BIN VER NEOS 480*360       V1.0.1 2026-06-15 22:05:24', b'\x22' * 64)
    pack_a = patch.UiPack(
        name='ui_test_a', label='Test UI A',
        banner='LVGL ALL BIN VER NEOS 480*360       V1.0.1 2026-11-11 22:29:50',
        raw_sha256=patch.digest(raw_a), payload_sha256=patch.digest(raw_a[:-16]),
        payload_bytes=len(raw_a) - 16, cdn_url=None,
    )
    monkeypatch.setattr(patch, 'UI_PACKS', (pack_a,))
    tgt = dataclasses.replace(patch.target_by_name('beta_20261111_0021'), ui_pack='ui_test_a')

    # 1. Matching device UI banner skips flashing completely
    plan, reason = patch_screen.resolve_external_ui_plan(tgt, device_ui_banner=pack_a.banner)
    assert plan is None and reason == 'up_to_date'

    # 2. Local matching UI file resolves to ExternalUiPlan
    ui_file = tmp_path / 'ui_a.bin'
    ui_file.write_bytes(raw_a)
    plan2, reason2 = patch_screen.resolve_external_ui_plan(tgt, device_ui_banner='OLD', ui_image_path=ui_file)
    assert plan2 is not None and reason2 == 'local_file' and plan2.sha256 == pack_a.payload_sha256

    # 3. Local mismatched UI file is rejected
    ui_wrong = tmp_path / 'ui_b.bin'
    ui_wrong.write_bytes(raw_b)
    with pytest.raises(ValueError, match='不匹配'):
        patch_screen.resolve_external_ui_plan(tgt, ui_image_path=ui_wrong)

    # 4. Different device banner + no CDN configured fails closed safely
    with pytest.raises(ValueError, match='尚未公开其 CDN'):
        patch_screen.resolve_external_ui_plan(tgt, device_ui_banner='OLD')

    # 5. Zip bundle lookup succeeds
    import zipfile
    zpath = tmp_path / 'official.zip'
    with zipfile.ZipFile(zpath, 'w') as zf:
        zf.writestr('fw/ui.bin', raw_a)
    plan3, reason3 = patch_screen.resolve_external_ui_plan(tgt, device_ui_banner='OLD', bundle_path=zpath)
    assert plan3 is not None and reason3 == 'local_bundle' and plan3.sha256 == pack_a.payload_sha256


def test_patch_screen_cli_guards_and_dry_run(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(patch_screen, 'REPO', tmp_path)  # Keep offline build outputs out of the repository.
    with pytest.raises(SystemExit) as exc_info:
        patch_screen.main(['--input', str(patch.BACKUP)])
    assert exc_info.value.code == 2

    rc = patch_screen.main(['--dry-run', '--backup', str(patch.BACKUP.parent)])
    assert rc == 0
    out = capsys.readouterr().out
    plan = json.loads(out[out.index('{'):])
    assert plan['patch_version'] == 6 and plan['flags'] == 255 and plan['flags2'] == 0x43F
    assert plan['variant'] == 'release' and not plan['experimental']
    assert plan['patched_sha256'] == plan['approved_sha256'] == patch.TARGETS[0].approved_release_sha256
    rc_restore = patch_screen.main(['--dry-run', '--restore', '--backup', str(patch.BACKUP.parent)])
    assert rc_restore == 0


def test_probe_json_discovers_primary_and_isolated_backups(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch):
    monkeypatch.setattr(patch_screen, 'find_dfu_device', lambda: (None, None))
    monkeypatch.setattr(patch_screen, '_aula_hub_running', lambda: False)
    bl, factory_bytes, cfg = _factory_boot_and_app()
    target = patch.TARGETS[0]
    primary = tmp_path / 'aula_neos75_backup'
    patch_screen.ensure_verified_backup(primary, bl, factory_bytes, cfg, target)
    # Create an isolated sibling backup and a corrupted sibling backup
    sib_ok = tmp_path / 'aula_neos75_backup_factory_20260906_2318_ae48c257_20261208_120000'
    patch_screen.ensure_verified_backup(sib_ok, bl, factory_bytes, cfg, target)
    sib_bad = tmp_path / 'aula_neos75_backup_broken'
    sib_bad.mkdir()
    (sib_bad / 'app_8000_7F000.bin').write_bytes(b'\x00' * 16)

    rc = patch_screen.main(['--probe-json', '--backup', str(primary)])
    assert rc == 0
    data = __import__('json').loads(capsys.readouterr().out)
    assert data['supports_backup_free_restore'] is True
    assert data['default_backup_dir'] == str(primary.resolve())
    by_name = {b['name']: b for b in data['backups']}
    assert by_name['aula_neos75_backup']['valid'] is True
    assert by_name[sib_ok.name]['valid'] is True
    assert by_name[sib_bad.name]['valid'] is False


@pytest.fixture
def cloud_stock(monkeypatch):
    """Use the official file when installed, otherwise exercise the cloud layout with a test-only digest."""
    target = patch.TARGETS[1]
    path = REPO / 'firmware' / '.tmp' / 'cloud420.bin'
    if path.is_file():
        return patch.check_input(path.read_bytes())
    data = bytearray(b'\xff' * patch.APP_SIZE)
    struct.pack_into('<II', data, 0, 0x2000c548, 0x81bd)
    _populate_stock_slots(data, target)
    target = replace(target, sha256=hashlib.sha256(data).hexdigest())
    monkeypatch.setattr(patch, 'TARGETS', (patch.TARGETS[0], target, *patch.TARGETS[2:]))
    return target, bytes(data)


def device_snapshot(target, stock, state):
    data = bytearray(stock)
    if state in ('patched', 'stock_with_tail'):
        data[0x4b000 - patch.BASE:0x4d000 - patch.BASE] = b'\x39' * 0x2000
    if state == 'patched':
        for _, address, *_ in (*target.hooks, *target.calls):
            data[address - patch.BASE:address - patch.BASE + 4] = bytes(4)
        data[target.init_table[0] - patch.BASE:target.init_table[0] - patch.BASE + 4] = bytes(4)
    return bytes(data)


@pytest.mark.parametrize('build', ['factory', 'cloud'])
def test_unpatch_only_reverses_exact_slots_and_runtime(build, cloud_stock):
    target, stock = cloud_stock if build == 'cloud' else (patch.TARGETS[0], _factory_boot_and_app()[1])
    for state in ('stock', 'stock_with_tail', 'patched'):
        device = device_snapshot(target, stock, state)
        assert patch.unpatch_to_stock(device) == (target, stock, state)
        if state != 'stock':
            with pytest.raises(ValueError):
                patch.check_input(device)
        for off in (0, target.hooks[0][1] - patch.BASE + 4, target.content_end - patch.BASE,
                    patch.CODE - patch.BASE - 1):
            broken = bytearray(device)
            broken[off] ^= 1
            with pytest.raises(ValueError):
                patch.unpatch_to_stock(bytes(broken))
    # A single changed slot is sufficient, even with an erased runtime.
    one = bytearray(stock)
    one[target.init_table[0] - patch.BASE + 3] ^= 1
    assert patch.unpatch_to_stock(bytes(one)) == (target, stock, 'patched')
    for wrong_size in (stock[:-1], stock + b'\xff', stock[:target.content_end - patch.BASE]):
        with pytest.raises(ValueError):
            patch.unpatch_to_stock(wrong_size)


@pytest.mark.parametrize(('last_addr', 'end'), [
    (None, 0x4b000), (0x4b000, 0x4c000), (0x4cfff, 0x4d000), (0x4d000, 0x4e000), (0x7efff, 0x7f000),
])
def test_restore_slice_covers_exact_dirty_sectors(last_addr, end):
    target = patch.TARGETS[0]
    _, stock, _ = _factory_boot_and_app()
    device = bytearray(stock)
    if last_addr:
        device[last_addr - patch.BASE] = 0
    image = patch_screen._build_restore_image(stock, bytes(device), target)
    assert image == stock[:end - patch.BASE]
    assert image[target.content_end - patch.BASE:] == b'\xff' * (end - target.content_end)
    device[:len(image)] = image
    assert hashlib.sha256(device).hexdigest() == target.sha256
    for bad_stock, bad_device in ((stock[:-1], stock), (stock, stock[:-1]), (stock[:-1] + b'x', stock)):
        with pytest.raises(ValueError):
            patch_screen._build_restore_image(bad_stock, bad_device, target)


def test_restore_selects_build_and_serial_and_respects_explicit_backup(tmp_path, cloud_stock):
    boot, stock, cfg = _factory_boot_and_app()
    target = patch.TARGETS[0]
    cloud, cloud_bytes = cloud_stock
    primary = tmp_path / 'backup'
    patch_screen.ensure_verified_backup(primary, boot, cloud_bytes, cfg, cloud, device_serial='SN')
    sibling, _ = patch_screen.ensure_verified_backup(primary, boot, stock, cfg, target, device_serial='SN')
    foreign = tmp_path / 'backup_zzz'
    patch_screen.ensure_verified_backup(foreign, boot, stock, cfg, target, device_serial='OTHER')
    device = device_snapshot(target, stock, 'stock_with_tail')

    def resolve(directory, mode, data=device, bl=boot):
        return patch_screen.resolve_restore_source(data, bl, directory, config=cfg, source_mode=mode,
                                                   default_backup_dir=primary, dev_serial='SN',
                                                   allow_unknown_bootloader=False)

    result = resolve(primary, 'auto')
    assert (result.backup_dir, result.source_kind, result.device_state) == (sibling, 'local_backup', 'stock_with_tail')
    assert result.ref_boot == boot and result.stock_app == stock and not result.backup_saved_new
    with pytest.raises(ValueError, match='跨构建'):
        resolve(primary, 'backup')
    with pytest.raises(ValueError, match='跨构建'):
        resolve(sibling, 'auto', cloud_bytes)
    with pytest.raises(ValueError, match='序列号'):
        resolve(foreign, 'auto')
    missing = tmp_path / 'missing'
    for mode in ('auto', 'backup'):
        with pytest.raises(ValueError, match='缺少必要文件'):
            resolve(missing, mode)
    for directory, created in ((missing, True), (sibling, False)):
        result = resolve(directory, 'unpatch')
        assert result.source_kind == 'flash_unpatch' and result.backup_saved_new == created
        assert result.backup_dir == directory and result.stock_app == stock
    # Unknown device content can be repaired with the selected validated backup only.
    corrupt = bytes([stock[0] ^ 1]) + stock[1:]
    assert resolve(sibling, 'backup', corrupt).device_state == 'unknown'
    with pytest.raises(ValueError, match='指定这台设备'):
        resolve(sibling, 'unpatch', corrupt)
    bad_boot = bytearray(boot)
    bad_boot[0x100] ^= 1
    with pytest.raises(ValueError, match='Bootloader'):
        resolve(missing, 'unpatch', bl=bytes(bad_boot))


def test_offline_restore_from_patch_dump_and_trimmed_release(tmp_path, capsys):
    _, stock, _ = _factory_boot_and_app()
    target = patch.TARGETS[0]
    image, _ = patch.build(stock, 'release', tmp_path / 'build')
    path = tmp_path / 'patched.bin'
    for data in (image, image.ljust(patch.APP_SIZE, b'\xff')):
        path.write_bytes(data)
        assert patch_screen.main(['--dry-run', '--restore', '--restore-source', 'unpatch', '--input', str(path)]) == 0
        payload = json.loads(capsys.readouterr().out.split('\n', 1)[1])
        assert payload['device_state'] == 'patched'
        assert payload['sha256'] == target.sha256 and payload['sectors'] == 70
    for mode in ('unpatch', 'backup', 'invalid'):
        with pytest.raises(SystemExit) as exc:
            patch_screen.main(['--dry-run', '--restore-source', mode])
        assert exc.value.code == 2


@pytest.fixture
def run_firmware_job(tmp_path, monkeypatch):
    """Run main's real JSONL, archive, confirmation, recovery and silence paths against memory."""
    boot, stock, config = _factory_boot_and_app()
    target = patch.TARGETS[0]
    backup = tmp_path / 'backup'
    lock = tmp_path / 'home' / 'flashing.lock'
    monkeypatch.setenv('NEOS75_HOME', str(lock.parent))
    monkeypatch.setattr(patch_screen, 'DEFAULT_BACKUP_DIR', backup)
    monkeypatch.setattr(patch_screen, 'ensure_aula_hub_closed', lambda: None)
    monkeypatch.setattr(patch_screen, 'ensure_toolchain_ready', lambda: None)
    dev = SimpleNamespace(iSerialNumber=1, serial_number='SN', bus=0, port_numbers=(1,), address=2)
    monkeypatch.setattr(patch_screen, 'find_dfu_device', lambda: (None, dev))

    def run(state='patched', *, args=('--restore',), existing=False, tamper=False, reply='confirm',
            fail_once=False, trial_pending=False, reset_at=None, auto_boot=True, prior_runner='waiting',
            display_error=False, device_app=None, device_boot=None, probe_build=None, probe_model='Neos75',
            probe_realtime=None, on_open=None, on_confirm=None):
        if existing:
            patch_screen.ensure_verified_backup(backup, boot, stock, config, target, device_serial='SN')
        if state == 'current':
            device = patch.build(stock, 'release', tmp_path / 'build')[0].ljust(patch.APP_SIZE, b'\xff')
        else:
            device = device_snapshot(target, stock, state)
        if state == 'unknown':
            device = b'x' + device[1:]
        if device_app is not None:
            device = device_app
        memory = bytearray((device_boot if device_boot is not None else boot) + device + config)
        if trial_pending:
            off = dfu_flash.TRIAL_ROW_OFF
            memory[off:off + dfu_flash.TRIAL_ROW_LEN] = dfu_flash.TRIAL_ROW_ACTIVE
        initial_boot = bytes(memory[:patch.BASE])
        writes = []
        now = 0
        probes = []
        resumes = []

        def live_hid():
            return bool(state == 'hid' or (writes and now >= 20 and (reset_at is None or now < reset_at))
                        or (state in ('current', 'baseline') and auto_boot and now >= 180))

        monkeypatch.setattr(patch_screen, 'unique_screen_path', lambda: 'hid' if live_hid() else None)
        monkeypatch.setattr(patch_screen, 'find_dfu_device', lambda: (None, None if live_hid() else dev))
        monkeypatch.setattr(patch_screen.dfu_ops, 'record_reboot_silence', lambda seconds: None)

        def sleep(seconds):
            nonlocal now
            assert lock.exists() == (not resumes)
            now += seconds

        def probe():
            assert lock.exists() and live_hid()
            probes.append(now)
            return dict(path='hid', model=probe_model, build=target.build_string if probe_build is None else probe_build,
                        realtime='--restore' not in args if probe_realtime is None else probe_realtime,
                        flags=255, flags2=patch.RELEASE_FLAGS2, proto_version=2, patch_version=patch.PATCH_VERSION)

        def resume(client, was_running):
            assert was_running and not lock.exists()
            resumes.append(now)

        def start(path, **kwargs):
            assert path == '/api/runner/start' and not resumes
            resume(None, True)

        def status(path, **kwargs):
            assert path == '/api/status' and not lock.exists()
            if not resumes:
                return {'device': {'state': 'idle'}, 'runner': {'state': 'stopped'}}
            return {'device': {'state': 'connected', 'session_id': 'new', 'build': target.build_string,
                               'capabilities': dict(proto_version=2, patch_version=6, flags=255, flags2=0x43f),
                               'dual_hid': {'active': True},
                               'display_trace': {'confirmed': 1, 'dual_confirmed': 1, 'first_ms': 810,
                                                 'first_error': {'stage': 'commit'} if display_error else None}},
                    'runner': {'state': 'running'}}

        client = SimpleNamespace(get=status, post=start)
        monkeypatch.setattr(patch_screen, 'pause_service', lambda: (client, prior_runner, 'old'))

        class MemorySession:
            def __init__(self, backend, device, plan=None, *, require_configured=False):
                assert device is dev
                self.gate = dfu_flash.Gate(plan)

            def read(self, address, length):
                return bytes(memory[address:address + length])

            def validate(self):
                self.gate.descriptors_ok = True

            def idle(self):
                pass

            def close(self):
                pass

            def write(self, on_progress=None):
                assert lock.exists() and self.gate.descriptors_ok
                plan = self.gate.plan
                writes.append(plan.image)
                self.gate.erase_attempted = True
                if fail_once and len(writes) == 1:
                    memory[patch.BASE:patch.BASE + dfu_flash.SECTOR] = b'\xff' * dfu_flash.SECTOR
                    raise OSError('模拟擦除后掉线')
                memory[patch.BASE:plan.end] = plan.padded
                self.gate.verify(self.read(patch.BASE, len(plan.padded)))
                self.gate.manifest_attempted = True

        class Output(io.StringIO):
            def write(self, line):
                event = json.loads(line)
                if event['type'] == 'prompt' and event['kind'] == 'confirm_write':
                    assert not writes
                    if on_confirm is not None:
                        on_confirm(event['details'])
                    else:
                        directory = Path(event['details']['backup_dir'])
                        # The permanent backup must already exist, including for first-time reconstruction.
                        assert (directory / 'app_8000_7F000.bin').read_bytes() == stock
                        if tamper:
                            (directory / 'app_8000_7F000.bin').write_bytes(device)
                return super().write(line)

        def open_memory(*, allow_ext_ui_read=False):
            if on_open is not None:
                on_open(allow_ext_ui_read)
            return None, dev, MemorySession(None, dev)

        output = Output()
        monkeypatch.setattr(sys, 'stdout', output)
        monkeypatch.setattr(sys, 'stdin', io.StringIO(json.dumps({'id': 'p1', 'action': reply}) + '\n'))
        monkeypatch.setattr(patch_screen, 'time', SimpleNamespace(monotonic=lambda: now, sleep=sleep))
        monkeypatch.setattr(patch_screen, 'probe_hid_screen', probe)
        monkeypatch.setattr(patch_screen, 'resume_service', resume)
        monkeypatch.setattr(patch_screen, 'open_dfu_with_driver_help', open_memory)
        monkeypatch.setattr(dfu_flash, 'Session', MemorySession)
        rc = patch_screen.main(['--gui-json', *args])
        events = [json.loads(line) for line in output.getvalue().splitlines()]
        # A read-only recovery can resume only after HID returns and passes both checks.
        mode = events[-1].get('mode')
        expected = {'restore': [20], 'patch': [85], 'already_latest': [265]}.get(mode, [])
        if 'baseline' in args:
            expected = []  # a baseline has no patched realtime display service to resume
        elif display_error:
            expected = [85]
        assert resumes == (expected if prior_runner else [])
        if writes:
            assert now >= 20
        if reset_at:
            assert now >= reset_at + 20
        assert memory[:patch.BASE] == initial_boot and memory[dfu_flash.LIMIT:] == config
        return SimpleNamespace(rc=rc, terminal=events[-1], events=events, prompts=[e for e in events if e['type'] == 'prompt'],
                               writes=writes, app=bytes(memory[patch.BASE:dfu_flash.LIMIT]), probes=probes,
                               stock=stock, backup=backup, resumes=resumes)
    return run


@pytest.mark.parametrize(('state', 'existing', 'source', 'sectors'), [
    ('patched', False, 'flash_unpatch', 69), ('patched', True, 'local_backup', 69),
    ('stock_with_tail', False, 'flash_unpatch', 69), ('stock', True, 'local_backup', 67),
])
def test_gui_restore_confirm_write_and_silence(run_firmware_job, state, existing, source, sectors):
    args = ('--restore', '--force') if state == 'stock' else ('--restore',)
    r = run_firmware_job(state, existing=existing, args=args)
    assert r.rc == 0 and r.terminal['mode'] == 'restore' and r.probes == [20]
    assert r.app == r.stock and len(r.writes) == 1
    assert len(r.writes[0]) == sectors * dfu_flash.SECTOR
    prompt, = r.prompts
    if state == 'stock_with_tail':
        assert '尾部' in prompt['message']
    for payload in (prompt['details'], r.terminal):
        assert payload['restore_source'] == source and payload['restore_source_label']
        assert payload['device_state'] == state and payload['sectors'] == sectors
        assert payload['sha256'] == payload['stock_sha256'] == patch.TARGETS[0].sha256
        assert payload['write_sha256'] == hashlib.sha256(r.writes[0]).hexdigest()
        assert payload['range'] == f'0x08000..0x{patch.BASE + len(r.writes[0]) - 1:05X}'
        assert payload['backup_dir'] == str(r.backup)
    assert patch_screen.verify_backup_dir(r.backup, expected_serial='SN', require_manifest=True)[2] == r.stock


@pytest.mark.parametrize('existing', [False, True])
def test_gui_refuses_backup_changed_during_confirmation(run_firmware_job, existing):
    r = run_firmware_job(existing=existing, tamper=True)
    assert r.rc == 1 and r.terminal['type'] == 'error'
    assert len(r.prompts) == 1 and not r.writes and not r.probes


@pytest.mark.parametrize(('state', 'reply', 'terminal'), [
    ('stock', 'confirm', 'already_stock'), ('patched', 'cancel', 'cancelled'), ('patched', 'continue', 'cancelled'),
])
def test_gui_restore_skips_erase(run_firmware_job, state, reply, terminal):
    r = run_firmware_job(state, reply=reply)
    assert r.rc == 0 and r.terminal['mode'] == terminal and not r.writes and not r.probes
    assert len(r.prompts) == (0 if state == 'stock' else 1)
    if state == 'stock':
        assert r.terminal['sectors'] == 0 and r.terminal['write_sha256'] is None


def test_gui_unknown_device_without_backup_stops_before_confirmation(run_firmware_job):
    r = run_firmware_job('unknown')
    assert r.rc == 1 and '原厂备份' in r.terminal['message']
    assert not r.writes and not r.prompts and not r.backup.exists()


def test_gui_archive_failure_stops_before_confirmation(run_firmware_job, monkeypatch):
    original_replace = os.replace

    def fail_publish(staged, destination):
        if not staged.is_dir():
            return original_replace(staged, destination)
        assert (staged / 'backup_meta.json').is_file()
        raise OSError('模拟备份发布失败')

    monkeypatch.setattr(patch_screen.os, 'replace', fail_publish)
    r = run_firmware_job()
    assert r.rc == 1 and '备份发布失败' in r.terminal['message']
    assert not r.writes and not r.prompts and not r.backup.exists()
    assert not list(r.backup.parent.glob('.backup.staging_*'))


def test_gui_restore_rollback_uses_identical_minimal_image(run_firmware_job):
    r = run_firmware_job(fail_once=True)
    image = r.stock[:0x4d000 - patch.BASE]
    assert r.rc == 1 and '已自动恢复原厂固件' in r.terminal['message']
    assert r.writes == [image, image] and r.app == r.stock and not r.probes


def test_gui_repatch_after_official_overwrite(run_firmware_job):
    r = run_firmware_job('stock_with_tail', args=())
    assert r.rc == 0 and r.terminal['mode'] == 'patch' and r.probes == [20, 85]
    assert r.terminal['display_verified'] and r.terminal['display']['observed_s'] >= 10
    assert patch_screen.verify_backup_dir(r.backup, expected_serial='SN', require_manifest=True)[2] == r.stock
    image, = r.writes
    assert hashlib.sha256(image).hexdigest() == patch.TARGETS[0].approved_release_sha256
    assert patch.unpatch_to_stock(r.app) == (patch.TARGETS[0], r.stock, 'patched')


@pytest.mark.parametrize('pending', [True, False])
@pytest.mark.parametrize('runner', [None, 'waiting'])
def test_dfu_current_release_waits_for_auto_boot_without_rewriting(run_firmware_job, pending, runner):
    r = run_firmware_job('current', args=(), trial_pending=pending, prior_runner=runner)
    assert r.rc == 0 and r.terminal['mode'] == 'already_latest'
    assert r.terminal['trial_pending'] is pending and r.terminal['sectors'] == 0
    assert not r.writes and r.probes == [200, 265] and not r.prompts
    assert r.terminal['display_verified'] is bool(runner)


def test_dfu_current_release_timeout_stays_read_only(run_firmware_job):
    r = run_firmware_job('current', args=(), auto_boot=False)
    assert r.rc == 1 and r.terminal['code'] == 'DISPLAY_UNVERIFIED'
    assert not r.writes and not r.probes and not r.prompts and not r.resumes


def test_verified_patch_does_not_start_a_stopped_runner(run_firmware_job):
    r = run_firmware_job('stock', args=(), prior_runner=None)
    assert r.rc == 0 and not r.resumes and r.probes == [20, 85]
    assert not r.terminal['display_verified'] and '尚未验证' in r.terminal['summary']


def test_display_error_after_verified_write_never_retries_or_rolls_back(run_firmware_job):
    r = run_firmware_job('stock', args=(), display_error=True)
    assert r.rc == 1 and r.terminal['code'] == 'DISPLAY_UNVERIFIED'
    assert len(r.writes) == 1 and r.resumes == [85]
    assert not any(e['type'] == 'done' for e in r.events)


def test_gui_trial_reset_after_first_hello_is_not_success_or_rollback(run_firmware_job):
    r = run_firmware_job('stock', args=(), reset_at=45)
    assert r.rc == 1 and r.terminal['type'] == 'error' and 'DFU' in r.terminal['message']
    assert len(r.writes) == 1 and r.probes == [20] and not r.resumes
    assert not any(e['type'] == 'done' for e in r.events)


def test_gui_missing_first_hello_does_not_restart_waiting_runner(run_firmware_job):
    r = run_firmware_job('stock', args=(), reset_at=5)
    assert r.rc == 1 and 'DFU' in r.terminal['message']
    assert len(r.writes) == 1 and not r.probes and not r.resumes


@pytest.mark.parametrize('fail_once', [False, True])
def test_gui_upgrade_before_ep0_without_backup(run_firmware_job, monkeypatch, fail_once):
    """A registered pre-V6 layout must upgrade and retain a fully verified stock rollback image."""
    target = patch.TARGETS[0]
    assert (282572, 'f1f4698fe3d5a9ced36a230715a739e9a25a52eb40113471441e17506bb272b8') in target.known_patch_images
    _, stock, _ = _factory_boot_and_app()
    old = device_snapshot(target, stock, 'patched').rstrip(b'\xff')
    known = (*target.known_patch_images, (len(old), patch.digest(old)))
    monkeypatch.setattr(patch, 'TARGETS', (replace(target, known_patch_images=known), *patch.TARGETS[1:]))
    result = run_firmware_job('patched', args=(), fail_once=fail_once)
    assert result.prompts[0]['details']['source_kind'] == 'device_patch'
    assert patch_screen.verify_backup_dir(result.backup, expected_serial='SN', require_manifest=True)[2] == stock
    if fail_once:
        assert result.rc == 1 and '已自动恢复原厂' in result.terminal['message']
        assert result.app == stock and not result.probes
    else:
        assert result.rc == 0 and result.terminal['info']['patch_version'] == 6
        assert result.terminal['info']['flags2'] == 0x43F and result.probes == [20, 85]
        assert patch.digest(result.writes[0]) == target.approved_release_sha256
        assert patch.unpatch_to_stock(result.app)[1] == stock


@pytest.mark.skipif(not shutil.which('node'), reason='requires Node for Electron IPC contract')
def test_electron_restore_ipc_validates_and_forwards_options():
    # Register the actual IPC handlers. Stub Electron lifecycle, filesystem and spawn so no job can start.
    script = r"""
const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const path = require('node:path');
const vm = require('node:vm');
const handlers = new Map();
const frame = {};
const winStub = { isDestroyed: () => false, webContents: { mainFrame: frame, send() {} } };
let argv;
let proc;
function spawn(py, args) {
  argv = Array.from(args);
  proc = Object.assign(new EventEmitter(), { stdout: new EventEmitter(), stderr: new EventEmitter() });
  return proc;
}
const app = { requestSingleInstanceLock: () => false, quit() {} };
const fs = { existsSync: () => true, mkdirSync() {}, statSync(p) {
  if (p === path.resolve('missing')) throw Error('missing');
  return { isDirectory: () => p === path.resolve('backup') };
} };
const modules = { electron: { app, ipcMain: { handle: (k, f) => handlers.set(k, f) }, powerSaveBlocker: { start: () => 1, stop() {}, isStarted: () => false } },
                  fs, child_process: { spawn } };
const ctx = vm.createContext({ require: k => modules[k] || require(k), __dirname: path.resolve('app'),
                               winStub, process: { platform: 'win32', argv: [], env: { NEOS75_HOME: 'home' } } });
vm.runInContext(require('node:fs').readFileSync('app/main.js', 'utf8') + '\nwin = winStub;', ctx);
const start = (opts, senderFrame = frame) => handlers.get('firmware-start')({ senderFrame }, { mode: 'restore', ...opts });
assert.equal(start({}, {}).ok, false);
for (const opts of [{ restoreSource: 'invalid' }, { restoreSource: null }, { backupDir: 1 },
                    { backupDir: 'missing' }, { backupDir: 'file' }, { mode: 'patch', restoreSource: 'backup' }]) {
  assert.equal(start(opts).ok, false);
}
assert.equal(argv, undefined);
for (const opts of [{}, { restoreSource: 'auto', backupDir: '  ' }, { restoreSource: 'backup' },
                    { restoreSource: 'unpatch' }, { restoreSource: 'backup', backupDir: 'backup' }]) {
  assert.equal(start(opts).ok, true);
  const expected = ['--gui-json', '--restore', '--restore-source', opts.restoreSource || 'auto'];
  if (opts.backupDir?.trim()) expected.push('--backup', path.resolve(opts.backupDir));
  assert.deepEqual(argv.slice(2), expected);
  proc.emit('exit', 0);
  assert.equal(start(opts).ok, false); // Final stdout and service cleanup may still be pending.
  proc.emit('close', 0);
}
"""
    subprocess.run(['node', '-e', script], cwd=REPO, check=True)


def test_gui_bridge_jsonl_framing_and_prompt_roundtrip():
    import io
    import json

    raw_out = io.StringIO()
    raw_in = io.StringIO(
        json.dumps({'id': 'p1', 'action': 'confirm'}) + '\n'
        + json.dumps({'id': 'p2', 'action': 'continue'}) + '\n'
    )
    bridge = patch_screen.GuiBridge(raw_out, raw_in)
    stream = patch_screen._LogCaptureStream(bridge.emit)
    stream.write('line one\nline two\r\n')
    bridge.step(1, 6, '检查环境')
    bridge.progress('download', 42.5, '100 / 250 MB')
    ans = bridge.prompt('confirm_write', '确认', '是否继续', {'sectors': 69})
    assert ans == 'confirm'
    # confirm_before_write strictly rejects `continue` (only accepts `confirm`)!
    prev_gui = patch_screen._GUI
    patch_screen._GUI = bridge
    try:
        assert patch_screen.confirm_before_write('确认写入？', assume_yes=False) is False
    finally:
        patch_screen._GUI = prev_gui
    # EOF returns cancel safely
    assert bridge.prompt('zadig', '驱动', '安装') == 'cancel'

    events = [json.loads(line) for line in raw_out.getvalue().splitlines() if line.strip()]
    assert [e['type'] for e in events] == ['log', 'log', 'step', 'progress', 'prompt', 'prompt', 'prompt']
    assert events[0]['text'] == 'line one' and events[1]['text'] == 'line two'
    assert events[3]['percent'] == 42.5

    # Broken stdout pipe must degrade silently to no-ops and NEVER raise during flashing/rollback!
    class BrokenPipeOut:
        def write(self, s):
            raise BrokenPipeError('parent GUI closed pipe')
        def flush(self):
            raise BrokenPipeError('parent GUI closed pipe')

    broken_bridge = patch_screen.GuiBridge(BrokenPipeOut(), io.StringIO(''))
    broken_bridge.emit({'type': 'log', 'text': 'sector written'})
    broken_bridge.progress('flash', 50.0, 'halfway')
    assert broken_bridge._broken is True


def test_safe_extract_zip_rejects_path_traversal(tmp_path: Path):
    zpath = tmp_path / 'evil.zip'
    with zipfile.ZipFile(zpath, 'w') as zf:
        zf.writestr('../escape.txt', 'boom')
    with zipfile.ZipFile(zpath, 'r') as zf:
        with pytest.raises(ValueError, match='越界'):
            patch_screen._safe_extract_zip(zf, tmp_path / 'out')


def test_toolchain_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fake_tc = tmp_path / 'custom_tc'
    (fake_tc / 'bin').mkdir(parents=True)
    for tool in ('gcc', 'nm', 'objcopy'):
        (fake_tc / 'bin' / patch.tool_name(tool)).write_bytes(b'stub')
    monkeypatch.setenv('NEOS75_TOOLCHAIN', str(fake_tc))
    assert patch.toolchain_dir() == fake_tc.resolve()
    assert patch.compiler() == (fake_tc / 'bin' / patch.tool_name('gcc')).resolve()


@pytest.fixture
def toolchain_dir(tmp_path, monkeypatch):
    directory = tmp_path / 'toolchain'
    monkeypatch.setenv('NEOS75_TOOLCHAIN', str(directory))
    monkeypatch.setattr(sys, 'platform', 'win32')
    monkeypatch.setattr(patch_screen, '_acquire_win_mutex', lambda name: None)
    monkeypatch.setattr(patch_screen.urllib.request, 'urlopen', lambda *a, **kw: pytest.fail('unexpected network'))
    return directory


def test_gui_toolchain_connection_failure_preserves_reason_and_leaves_no_part(toolchain_dir, monkeypatch):
    output = io.StringIO()
    monkeypatch.setattr(sys, 'stdout', output)
    monkeypatch.setattr(sys, 'stdin', io.StringIO())
    monkeypatch.setattr(patch_screen.urllib.request, 'urlopen', Mock(side_effect=TimeoutError('proxy timed out')))
    monkeypatch.setattr(patch_screen, 'ensure_aula_hub_closed', lambda: pytest.fail('unexpected next step'))

    assert patch_screen.main(['--gui-json']) == 1
    event = json.loads(output.getvalue().splitlines()[-1])
    assert event['type'] == 'error' and '下载' in event['message'] and 'proxy timed out' in event['message']
    assert 'WinError 32' not in event['message']
    assert not list(toolchain_dir.parent.rglob('*.part'))


@pytest.mark.parametrize('failure', ['interrupted', 'cancelled', 'bad_hash', 'cleanup_denied'])
def test_partial_download_cleanup_preserves_primary_failure(toolchain_dir, monkeypatch, failure):
    response = io.BytesIO(b'partial')
    response.headers = {}
    monkeypatch.setattr(patch_screen.urllib.request, 'urlopen', Mock(return_value=response))
    if failure in ('interrupted', 'cleanup_denied'):
        monkeypatch.setattr(response, 'read', Mock(side_effect=[b'partial', ConnectionResetError('connection reset')]))
        expected, reason = RuntimeError, '下载.*connection reset'
    elif failure == 'cancelled':
        expected, reason = patch_screen.CancelledByUser, 'cancelled'
        monkeypatch.setattr(patch_screen, '_check_cancelled', Mock(side_effect=expected(reason)))
    else:
        expected, reason = ValueError, 'SHA-256 校验失败'

    if failure == 'cleanup_denied':
        monkeypatch.setattr(Path, 'unlink', Mock(side_effect=PermissionError('cleanup denied')))
    with pytest.raises(expected, match=reason):
        patch_screen.ensure_toolchain_ready()
    assert response.closed and not toolchain_dir.exists()
    parts = list(toolchain_dir.parent.rglob('*.part'))
    if failure == 'cleanup_denied':
        part, = parts
        assert part.read_bytes() == b'partial'
    else:
        assert not parts


def test_toolchain_retries_bad_cache_delete_zip_publish_and_backup(toolchain_dir, monkeypatch):
    cache = toolchain_dir.parent / '.toolchain_tmp'
    cache.mkdir()
    archive = cache / 'arm-gnu-toolchain-14.3.rel1.zip'
    archive.write_bytes(b'bad cache')
    toolchain_dir.mkdir()
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, 'w') as zf:
        for name in ('gcc', 'nm', 'objcopy'):
            zf.writestr(f'bin/arm-none-eabi-{name}.exe', name.encode())
    response = io.BytesIO(payload.getvalue())
    response.headers = {}
    monkeypatch.setattr(patch_screen, 'ARM_GCC_SHA256', patch_screen.digest(payload.getvalue()))
    monkeypatch.setattr(patch_screen.urllib.request, 'urlopen', Mock(return_value=response))
    monkeypatch.setattr(patch_screen.time, 'sleep', lambda seconds: None)

    original_unlink, original_replace = Path.unlink, Path.replace
    attempts = {'delete': 0, 'publish': 0, 'backup': 0}

    def busy_unlink(source, **kwargs):
        if source == archive:
            attempts['delete'] += 1
            if attempts['delete'] == 1:
                raise OSError(errno.EBUSY, 'cache busy')
        return original_unlink(source, **kwargs)

    def busy_replace(source, destination):
        if destination == archive or source == toolchain_dir:
            op = 'publish' if destination == archive else 'backup'
            attempts[op] += 1
            if attempts[op] == 1:
                raise PermissionError(errno.EACCES, 'access denied')
        return original_replace(source, destination)

    monkeypatch.setattr(Path, 'unlink', busy_unlink)
    monkeypatch.setattr(Path, 'replace', busy_replace)
    assert patch_screen.ensure_toolchain_ready().read_bytes() == b'gcc'
    assert attempts == {'delete': 2, 'publish': 2, 'backup': 2}
    assert list(cache.iterdir()) == [archive] and archive.read_bytes() == payload.getvalue()


@pytest.mark.parametrize('failure', ['transient', 'persistent', 'rollback_blocked', 'cancelled'])
def test_toolchain_replace_retries_and_protects_previous_install(toolchain_dir, monkeypatch, failure):
    cache = toolchain_dir.parent / '.toolchain_tmp'
    cache.mkdir()
    archive = cache / 'arm-gnu-toolchain-14.3.rel1.zip'
    with zipfile.ZipFile(archive, 'w') as zf:
        for name in ('gcc', 'nm', 'objcopy'):
            zf.writestr(f'arm/bin/arm-none-eabi-{name}.exe', b'new')
    monkeypatch.setattr(patch_screen, 'ARM_GCC_SHA256', patch_screen.digest(archive.read_bytes()))
    toolchain_dir.mkdir()
    (toolchain_dir / 'old-file').write_bytes(b'original')
    publish, restore = [], []
    original_replace = Path.replace

    def locked_replace(source, destination):
        if destination == toolchain_dir:
            if source.name == 'arm':
                publish.append(source)
                if failure != 'transient' or len(publish) == 1:
                    raise OSError(errno.EACCES, 'sharing violation', str(source), 32)
            else:
                restore.append(source)
                if failure == 'rollback_blocked' or len(restore) == 1:
                    raise PermissionError('backup busy')
        return original_replace(source, destination)

    def check_cancelled():
        if failure == 'cancelled' and publish:
            raise patch_screen.CancelledByUser('cancelled')

    monkeypatch.setattr(Path, 'replace', locked_replace)
    monkeypatch.setattr(patch_screen.time, 'sleep', lambda seconds: None)
    monkeypatch.setattr(patch_screen, '_check_cancelled', check_cancelled)
    if failure == 'transient':
        assert patch_screen.ensure_toolchain_ready().read_bytes() == b'new'
        assert len(publish) == 2 and not restore
    else:
        expected = patch_screen.CancelledByUser if failure == 'cancelled' else RuntimeError
        with pytest.raises(expected) as exc:
            patch_screen.ensure_toolchain_ready()
        if failure != 'cancelled':
            assert 1 < len(publish) < 10
            for detail in ('安装新工具链目录', str(publish[0]), str(toolchain_dir), 'sharing violation', '占用'):
                assert detail in str(exc.value)
        if failure == 'rollback_blocked':
            backup, = cache.glob('toolchain_old_*')
            for detail in ('恢复原工具链目录', 'backup busy', str(backup)):
                assert detail in str(exc.value)
            assert (backup / 'old-file').read_bytes() == b'original' and not toolchain_dir.exists()
        else:
            assert len(restore) == 2 and (toolchain_dir / 'old-file').read_bytes() == b'original'
    assert not list(cache.glob('gcc_extract_*'))
    if failure != 'rollback_blocked':
        assert not list(cache.glob('toolchain_old_*'))


def test_prebuilt_bundle_compiles_all_targets_and_applies_without_gcc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    prebuilt = tmp_path / 'prebuilt'
    manifests = patch.build_prebuilt_bundle(prebuilt)
    assert [m['target'] for m in manifests] == [t.name for t in patch.TARGETS]
    assert patch.prebuilt_ready(prebuilt) is True
    for t in patch.TARGETS:
        code_path = prebuilt / t.name / 'rt_release_code.bin'
        assert code_path.is_file() and 4000 < code_path.stat().st_size < 16000

    # Applying prebuilt must work with zero Arm GCC access and produce byte-identical approved SHA-256.
    _, factory_bytes, _ = _factory_boot_and_app()
    monkeypatch.setenv('NEOS75_TOOLCHAIN', str(tmp_path / 'no_gcc'))
    monkeypatch.setattr(patch, 'compiler', lambda: pytest.fail('prebuilt apply must not invoke Arm GCC'))
    image, meta = patch.apply_prebuilt(factory_bytes, tmp_path / 'out', base_dir=prebuilt)
    assert meta['source'] == 'prebuilt'
    assert hashlib.sha256(image).hexdigest() == patch.TARGETS[0].approved_release_sha256
    assert (tmp_path / 'out' / 'neos75_rt_release.bin').read_bytes() == image

    # Tampering with a single byte of the prebuilt runtime must fail validation.
    code_file = prebuilt / patch.TARGETS[0].name / 'rt_release_code.bin'
    bad = bytearray(code_file.read_bytes())
    bad[0] ^= 0xFF
    code_file.write_bytes(bytes(bad))
    assert patch.prebuilt_ready(prebuilt) is False
    with pytest.raises(ValueError, match='SHA-256'):
        patch.apply_prebuilt(factory_bytes, base_dir=prebuilt)


def test_gui_patch_uses_prebuilt_without_downloading_toolchain(run_firmware_job, tmp_path: Path,
                                                               monkeypatch: pytest.MonkeyPatch):
    prebuilt = tmp_path / 'prebuilt'
    patch.build_prebuilt_bundle(prebuilt)
    monkeypatch.setenv('NEOS75_PREBUILT', str(prebuilt))
    monkeypatch.setenv('NEOS75_TOOLCHAIN', str(tmp_path / 'no_gcc'))
    monkeypatch.setattr(patch_screen, 'ensure_toolchain_ready',
                        lambda: pytest.fail('prebuilt patch must skip toolchain download'))
    monkeypatch.setattr(patch, 'compiler', lambda: pytest.fail('prebuilt patch must not require gcc'))
    monkeypatch.setattr(patch, 'build', lambda *a, **kw: pytest.fail('prebuilt patch must not compile with gcc'))

    r = run_firmware_job('stock', args=())
    assert r.rc == 0 and r.terminal['mode'] == 'patch' and r.probes == [20, 85]
    assert r.prompts[0]['details']['patch_version'] == 6 and r.prompts[0]['details']['flags2'] == 0x43F
    assert r.terminal['info']['flags2'] == 0x43F and '无需发送图像' in r.terminal['summary']
    image, = r.writes
    assert hashlib.sha256(image).hexdigest() == patch.TARGETS[0].approved_release_sha256
    step_titles = [e['title'] for e in r.events if e['type'] == 'step']
    assert '内置补丁' in step_titles[0]


def test_probe_json_reports_prebuilt_and_bundled_zadig(tmp_path: Path, capsys: pytest.CaptureFixture[str],
                                                       monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(patch_screen, 'find_dfu_device', lambda: (None, None))
    monkeypatch.setattr(patch_screen, '_aula_hub_running', lambda: False)
    prebuilt = tmp_path / 'prebuilt'
    zadig = tmp_path / 'zadig-2.9.exe'
    monkeypatch.setenv('NEOS75_PREBUILT', str(prebuilt))
    monkeypatch.setenv('NEOS75_ZADIG', str(zadig))

    assert patch_screen.main(['--probe-json', '--backup', str(tmp_path / 'bak')]) == 0
    before = json.loads(capsys.readouterr().out)
    assert before['latest_patch_version'] == 6 and before['latest_flags'] == 255 and before['latest_flags2'] == 0x43F
    assert before['supported_targets'] and not any(t['hw_verified'] for t in before['supported_targets'])
    assert before['prebuilt_ready'] is False
    assert before['patch_engine'] == 'toolchain'
    assert before['zadig_bundled'] is False

    patch.build_prebuilt_bundle(prebuilt)
    zadig.write_bytes(b'MZ-fake-zadig')
    assert patch_screen.main(['--probe-json', '--backup', str(tmp_path / 'bak')]) == 0
    after = json.loads(capsys.readouterr().out)
    assert after['latest_patch_version'] == 6 and after['latest_flags2'] == 0x43F
    assert not any(t['hw_verified'] for t in after['supported_targets'])
    assert after['prebuilt_ready'] is True
    assert after['patch_engine'] == 'prebuilt'
    assert after['zadig_bundled'] is (sys.platform == 'win32')


def test_open_dfu_bundled_zadig_prompt_and_pnp_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    zadig = tmp_path / 'zadig-2.9.exe'
    zadig.write_bytes(b'MZ-fake-zadig')
    monkeypatch.setenv('NEOS75_ZADIG', str(zadig))
    dev = SimpleNamespace(iSerialNumber=0)
    monkeypatch.setattr(patch_screen, 'find_dfu_device', lambda: ('backend', dev))
    monkeypatch.setattr(patch_screen.time, 'sleep', lambda s: None)

    attempts = 0

    monkeypatch.setattr(sys, 'platform', 'win32')

    class TransitionSession:
        def __init__(self, backend, device, plan=None, *, allow_config_prepare=False):
            nonlocal attempts
            attempts += 1
            # 1st attempt: driver not bound -> show bundled Zadig prompt.
            # 2nd attempt (immediately after Zadig exits): brief PnP transition -> auto-retry without re-prompting.
            # 3rd attempt: WinUSB ready -> succeed!
            if attempts in (1, 2):
                raise NotImplementedError('Operation not supported or unimplemented on this platform')

        def validate(self):
            pass

        def idle(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(dfu_flash, 'Session', TransitionSession)
    prompts = []

    class StubGui:
        def check_cancelled(self):
            pass

        def prompt(self, kind, title, message, details=None):
            prompts.append((kind, title, message, details))
            return 'continue'

    prev_gui = patch_screen._GUI
    patch_screen._GUI = StubGui()
    try:
        backend, got_dev, session = _REAL_OPEN_DFU_WITH_DRIVER_HELP(wait_s=1.0)
        assert backend == 'backend' and got_dev is dev and isinstance(session, TransitionSession)
    finally:
        patch_screen._GUI = prev_gui

    assert attempts == 3
    assert len(prompts) == 1
    kind, _title, msg, details = prompts[0]
    assert kind == 'zadig' and details['bundled'] is True
    assert '离线 Zadig' in msg
    assert any('打开内置驱动工具（Zadig）' in s for s in details['steps'])


@pytest.mark.parametrize('version, flags, flags2, skip', [
    (4, 127, 0, False), (5, 255, 0x3F, False), (5, 255, 0x43F, False),
    (6, 255, 0x43F, True), (6, 255, None, False), (6, 255, 0x3F, False),
    (6, 127, 0x43F, False), (6, 255, 0xC3F, False),
    (7, 255, 0xC3F, True), (7, 255, 0x47F, False), (7, 255, 0x43E, False),
])
def test_patch_version_upgrade_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version, flags, flags2, skip):
    """V5 dual has the same capability bits as V6, but must still upgrade without --force."""
    monkeypatch.setenv('NEOS75_HOME', str(tmp_path / 'home'))
    monkeypatch.setattr(patch_screen, 'DEFAULT_BACKUP_DIR', tmp_path / 'bak')
    monkeypatch.setattr(patch_screen, 'ensure_aula_hub_closed', lambda: None)
    monkeypatch.setattr(patch_screen, 'ensure_toolchain_ready', lambda: None)
    monkeypatch.setattr(patch_screen, 'pause_service', lambda: (None, None, None))
    monkeypatch.setattr(patch_screen, 'resume_service', lambda *_: None)
    monkeypatch.setattr(patch_screen, 'find_dfu_device', lambda: (None, None))
    monkeypatch.setattr(patch_screen.GuiBridge, '_read_loop', lambda self: None)
    entered: list[str] = []

    def fake_enter(expected_path=None):
        entered.append('dfu')
        raise RuntimeError('reached_dfu_upgrade')

    monkeypatch.setattr(patch_screen, 'enter_dfu_via_hid', fake_enter)

    info = dict(model='Neos75', build=patch.TARGETS[0].build_string, realtime=True,
                flags=flags, proto_version=2, patch_version=version, path='p0')
    if flags2 is not None:
        info['flags2'] = flags2
    monkeypatch.setattr(patch_screen, 'probe_hid_screen', lambda: info)
    output = io.StringIO()
    monkeypatch.setattr(sys, 'stdout', output)
    rc = patch_screen.main(['--gui-json'])
    terminal = json.loads(output.getvalue().splitlines()[-1])
    if skip:
        assert rc == 0 and terminal['mode'] == 'already_latest' and entered == []
    else:
        assert rc == 1 and 'reached_dfu_upgrade' in terminal['message'] and entered == ['dfu']


def test_backup_free_registered_patch_upgrade_and_corrupted_rejection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A genuine registered v3/v4 patch upgrades in place without a prior backup; corrupted code/backup aborts."""
    monkeypatch.setenv('NEOS75_HOME', str(tmp_path / 'home'))
    bl, factory_bytes, cfg = _factory_boot_and_app()
    patched_img, _ = patch.build(factory_bytes, 'release', tmp_path / 'built')
    patched_full = patched_img + b'\xff' * (patch.APP_SIZE - len(patched_img))

    # 1. Real v3 -> v4 upgrade: when the shipped v3l binary exists locally, verify it upgrades backup-free;
    #    also verify a distinct registered prior build upgrades backup-free on clean checkouts.
    shipped_v3l = patch.ROOT / 'build' / 'auto_dryrun' / 'neos75_rt_release.bin'
    if shipped_v3l.is_file() and patch.digest(shipped_v3l.read_bytes()) == '209be02c12840aca1c424a83148292fb93a21b305d17b9787bc5c4137d836f73':
        v3l_full = shipped_v3l.read_bytes().ljust(patch.APP_SIZE, b'\xff')
        src_v3l = patch_screen.resolve_patch_source(
            v3l_full, bl, cfg, tmp_path / 'v3l_fresh_bak', dev_serial='SN1',
            allow_cloud_fallback=True, hid_was_realtime=True,
        )
        assert src_v3l.source_kind == 'device_patch' and src_v3l.build_stock_app == factory_bytes

    v3_img = bytearray(patched_img)
    for site, _ in patch.EP0_IRQ[patch.TARGETS[0].name]:
        off = site - patch.BASE
        v3_img[off:off + 4] = factory_bytes[off:off + 4]
    v3_img[-4:] = b'V3RL'
    v3_bytes = bytes(v3_img)
    v3_full = v3_bytes + b'\xff' * (patch.APP_SIZE - len(v3_bytes))
    orig_target = patch.TARGETS[0]
    from dataclasses import replace as dc_replace
    monkeypatch.setattr(patch, 'TARGETS', (
        dc_replace(orig_target, known_patch_images=(*orig_target.known_patch_images, (len(v3_bytes), patch.digest(v3_bytes)))),
        *patch.TARGETS[1:],
    ))
    fresh_bak = tmp_path / 'fresh_bak'
    src = patch_screen.resolve_patch_source(
        v3_full, bl, cfg, fresh_bak, dev_serial='SN1', allow_cloud_fallback=True, hid_was_realtime=True,
    )
    assert src.source_kind == 'device_patch' and src.target.name == 'factory_20260906_2318'
    assert src.build_stock_app == factory_bytes and src.rollback_stock_app == factory_bytes
    assert src.backup_saved_new is True and (fresh_bak / 'app_8000_7F000.bin').read_bytes() == factory_bytes

    # 2. Corrupted runtime bytes on a known target MUST be rejected and NEVER trigger Option C fallback.
    corrupted_rt = bytearray(v3_full)
    corrupted_rt[patch.CODE - patch.BASE + 20] ^= 0xFF
    with pytest.raises(ValueError, match='官方补丁镜像'):
        patch_screen.resolve_patch_source(
            bytes(corrupted_rt), bl, cfg, tmp_path / 'corrupt_rt_bak', dev_serial='SN1', allow_cloud_fallback=True,
        )
    # A V6 image with changed code cannot acquire the extra EP0 slots via a developer override.
    corrupted_v6 = bytearray(patched_full)
    corrupted_v6[patch.CODE - patch.BASE + 20] ^= 0xFF
    assert not patch_screen._is_verified_patch_of(bytes(corrupted_v6), factory_bytes, orig_target, allow_unregistered=True)
    with pytest.raises(ValueError, match='已报告运行实时补丁'):
        patch_screen.resolve_patch_source(bytes(corrupted_v6), bl, cfg, tmp_path / 'corrupt_v6',
                                          hid_was_realtime=True, allow_cloud_fallback=True)

    # 3. Corrupted STOCK code region inside a patched image (carries runtime magic at CODE+) MUST NOT trigger Option C!
    corrupted_stock = bytearray(patched_full)
    corrupted_stock[0x1200] ^= 0xFF
    with pytest.raises(ValueError, match='实时补丁运行库特征|DFU 模式'):
        patch_screen.resolve_patch_source(
            bytes(corrupted_stock), bl, cfg, tmp_path / 'corrupt_st_bak', dev_serial='SN1',
            allow_cloud_fallback=True,
            hid_stock_info={'realtime': False, 'model': 'ZG06_2.31_V2.0', 'build': 'V1.0.3 Sep  6 2026 23:18:16'},
        )

    # 4. Healthy registered v3 patch + corrupted local backup manifest MUST abort (NEVER fall back to Option C!).
    bad_bak = tmp_path / 'bad_manifest_bak'
    patch_screen.ensure_verified_backup(bad_bak, bl, factory_bytes, cfg, orig_target, device_serial='SN1')
    (bad_bak / 'sha256.json').write_text('{corrupt', encoding='utf-8')
    with pytest.raises(ValueError, match='损坏'):
        patch_screen.resolve_patch_source(
            v3_full, bl, cfg, bad_bak, dev_serial='SN1', allow_cloud_fallback=True, hid_was_realtime=True,
        )

    # 5. Post-flash verification rejects even V5 dual when V6 was requested.
    monkeypatch.setattr(patch_screen, 'wait_for_reboot_silence', lambda _: None)
    monkeypatch.setattr(patch_screen, 'probe_hid_screen', lambda: dict(
        model='Neos75', build='V1.0.3', realtime=True, flags=255, flags2=0x43F, proto_version=2, patch_version=5,
    ))
    with pytest.raises(RuntimeError, match='验收未通过.*V6 正式版'):
        patch_screen.wait_and_verify_boot(0.0, True, fresh_bak)
    monkeypatch.setattr(patch_screen, 'probe_hid_screen', lambda: dict(
        model='Neos75', build='V1.0.3', realtime=True, flags=255, flags2=0x43F, proto_version=2, patch_version=6,
    ))
    assert patch_screen.wait_and_verify_boot(0.0, True, fresh_bak)['patch_version'] == 6


def _make_synthetic_aula_stock(factory_bytes: bytes, build_banner: bytes, *, extend_past_release: bool = False) -> bytes:
    """Create a realistic unknown AULA stock App image with a valid USB DFU 1.1 suffix & inverted CRC-32."""
    import zlib
    orig_end = patch.TARGETS[0].content_end - patch.BASE
    body = bytearray(factory_bytes[:orig_end - 16].replace(b'V1.0.3 Sep  6 2026 23:18:16', build_banner))
    if extend_past_release:
        # Grow past the last V6 sector to test trailing-sector FF cleanup and full custom restore.
        body.extend(b'\xaa' * (0x46120 - len(body)))
    prefix = bytes.fromhex('ffff00104255000155464410')
    payload = bytes(body) + prefix
    crc = (~zlib.crc32(payload)) & 0xFFFFFFFF
    full = payload + struct.pack('<I', crc)
    return full.ljust(patch.APP_SIZE, b'\xff')


def test_option_c_cdn_verify_tamper_and_full_custom_stock_lifecycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Older/same-era unknown AULA stock passes Option C; newer builds are blocked from downgrading."""
    monkeypatch.setenv('NEOS75_HOME', str(tmp_path / 'home'))
    bl, factory_bytes, cfg = _factory_boot_and_app()
    factory_target = patch.TARGETS[0]

    custom_build = 'V1.0.2 Aug 15 2026 10:00:00'
    custom_bytes = _make_synthetic_aula_stock(factory_bytes, custom_build.encode('ascii'), extend_past_release=True)
    hid_ok = {'realtime': False, 'model': 'ZG06_2.31_V2.0', 'build': custom_build}

    # 1. Tampered CDN payload MUST be rejected strictly before any write.
    class FakeResp(io.BytesIO):
        def __init__(self, data: bytes):
            super().__init__(data)
            self.headers = {'Content-Length': str(len(data))}
        def __enter__(self): return self
        def __exit__(self, *a): pass

    monkeypatch.setattr(patch_screen.urllib.request, 'urlopen', lambda req, timeout=30: FakeResp(b'BAD_FIRMWARE'))
    with pytest.raises(ValueError, match='SHA-256'):
        patch_screen.download_official_cloud_stock(cache_path=tmp_path / 'cache' / 'cloud.bin')

    local_cloud = patch.ROOT / '.tmp' / 'cloud420.bin'
    if local_cloud.is_file():
        raw_cloud = local_cloud.read_bytes()
        monkeypatch.setattr(patch_screen.urllib.request, 'urlopen', lambda req, timeout=30: FakeResp(raw_cloud))
        c_tgt, c_pad = patch_screen.download_official_cloud_stock(cache_path=tmp_path / 'cache' / 'cloud.bin')
        assert c_tgt.name == 'cloud_20260906_2047' and patch.digest(c_pad) == c_tgt.sha256

    # 2. Security guards before Option C can ever touch network or archive:
    cdn_calls = []
    monkeypatch.setattr(patch_screen, 'download_official_cloud_stock',
                        lambda *a, **kw: (cdn_calls.append(1), (factory_target, factory_bytes))[1])

    # 2a. Unknown Bootloader MUST block Option C with ZERO network calls — even when allow_unknown_bootloader=True!
    bad_bl = bytearray(bl)
    bad_bl[0x200] ^= 0xFF
    with pytest.raises(ValueError, match='已验证列表'):
        patch_screen.resolve_patch_source(
            custom_bytes, bytes(bad_bl), cfg, tmp_path / 'bad_bl_bak',
            dev_serial='SN2', allow_unknown_bootloader=True, hid_stock_info=hid_ok,
        )

    # 2b. Device already in DFU (no live HID stock verification) MUST block Option C!
    with pytest.raises(ValueError, match='已在 DFU 模式'):
        patch_screen.resolve_patch_source(
            custom_bytes, bl, cfg, tmp_path / 'already_dfu_bak', dev_serial='SN2', hid_stock_info=None,
        )

    # 2c. 1-bit corruption in stock code (vectors/ZG06/banner intact) MUST fail DFU CRC-32 and block Option C!
    corrupt_1bit = bytearray(custom_bytes)
    corrupt_1bit[0x2000] ^= 0x01
    with pytest.raises(ValueError, match='DFU CRC-32'):
        patch_screen.resolve_patch_source(
            bytes(corrupt_1bit), bl, cfg, tmp_path / 'corrupt_1bit_bak', dev_serial='SN2', hid_stock_info=hid_ok,
        )

    # 2d. Empty/missing/whitespace HID build string MUST block Option C!
    for bad_build in ('', '   ', None):
        with pytest.raises(ValueError, match='HID 构建串'):
            patch_screen.resolve_patch_source(
                custom_bytes, bl, cfg, tmp_path / 'empty_hid_bak', dev_serial='SN2',
                hid_stock_info={'realtime': False, 'model': 'ZG06_2.31_V2.0', 'build': bad_build},
            )

    # 2e. If HID reported realtime before DFU, unrecognized flash MUST NOT enter Option C.
    with pytest.raises(ValueError, match='已报告运行实时补丁'):
        patch_screen.resolve_patch_source(
            custom_bytes, bl, cfg, tmp_path / 'rt_unk_bak', dev_serial='SN2', hid_was_realtime=True,
        )

    # 2f. Newer unknown official builds (higher version or later calendar day than cloud baseline)
    #     MUST be blocked from downgrading to the older cloud baseline, with ZERO CDN calls or backups!
    for newer_build in ('V1.0.3 Nov 11 2026 00:21:02', 'V1.0.5 Oct 12 2026 10:00:00'):
        newer_bytes = _make_synthetic_aula_stock(factory_bytes, newer_build.encode('ascii'))
        newer_bak = tmp_path / f'newer_bak_{newer_build[:6].replace(".", "_")}'
        with pytest.raises(ValueError, match='高于当前云端回退基线'):
            patch_screen.resolve_patch_source(
                newer_bytes, bl, cfg, newer_bak, dev_serial='SN2',
                hid_stock_info={'realtime': False, 'model': 'ZG06_2.31_V2.0', 'build': newer_build},
            )
        assert not newer_bak.exists()
    assert cdn_calls == []

    # 3. Compatible Bootloader + intact DFU CRC-32 + live HID match activates Option C!
    bak_dir = tmp_path / 'opt_c_bak'
    src = patch_screen.resolve_patch_source(custom_bytes, bl, cfg, bak_dir, dev_serial='SN2', hid_stock_info=hid_ok)
    assert src.source_kind == 'official_cloud_cdn' and src.rollback_is_custom is True
    assert src.rollback_stock_app == custom_bytes and src.build_stock_app == factory_bytes
    assert src.device_build_string == custom_build
    assert (bak_dir / 'app_8000_7F000.bin').read_bytes() == custom_bytes
    discovered = patch_screen.discover_backups(bak_dir)
    assert discovered and discovered[0]['valid'] is True and discovered[0]['target'] == 'custom_stock'

    # Offline --dry-run --restore --restore-source backup accepts the verified custom_stock backup.
    assert patch_screen.run_dry(bak_dir / 'app_8000_7F000.bin', bak_dir, restore=True, restore_source='backup') == 0

    # Trailing sectors past the release get padded with 0xFF so flash matches a clean registered patch.
    patched_img, _ = patch.build(src.build_stock_app, 'release', tmp_path / 'opt_c_build')
    write_img = patch_screen._pad_patch_write_image(patched_img, custom_bytes)
    assert len(write_img) > len(patched_img) and len(write_img) % dfu_flash.SECTOR == 0
    flashed_app = write_img + b'\xff' * (patch.APP_SIZE - len(write_img))

    # 4. Subsequent in-place patch upgrade leaves user's custom_stock backup untouched and stages transient rollback!
    src_upg = patch_screen.resolve_patch_source(
        flashed_app, bl, cfg, bak_dir, dev_serial='SN2', hid_was_realtime=True,
        transient_rollback_dir=tmp_path / 'opt_c_bak_runs' / 'rollback_stock',
    )
    assert src_upg.source_kind == 'device_patch' and src_upg.rollback_is_custom is False
    assert src_upg.rollback_stock_app == factory_bytes and src_upg.build_stock_app == factory_bytes
    assert src_upg.backup_dir != bak_dir and (bak_dir / 'app_8000_7F000.bin').read_bytes() == custom_bytes

    # 5. Subsequent --restore:
    #    - `auto` mode (BOTH default dir AND non-default `--backup <dir>`) MUST NEVER silently pick
    #      `custom_stock` — even when only 1 backup exists on disk and live Config is identical (since DFU
    #      bootloaders share generic serials like UB32 and fresh keyboards share identical factory Config!).
    with pytest.raises(ValueError, match='自动模式不会静默选择自定义原厂备份'):
        patch_screen.resolve_restore_source(
            flashed_app, bl, bak_dir, source_mode='auto', default_backup_dir=bak_dir,
            dev_serial='SN2', allow_unknown_bootloader=False, config=cfg,
        )
    with pytest.raises(ValueError, match='无法在自动模式中唯一确认'):
        patch_screen.resolve_restore_source(
            flashed_app, bl, bak_dir, source_mode='auto', default_backup_dir=tmp_path / 'other_default_bak',
            dev_serial='SN2', allow_unknown_bootloader=False, config=cfg,
        )
    #    - Explicit `source_mode='backup'` restores the user's OWN original custom_stock byte-for-byte
    #      (even if the user changed screen settings / Config since backing up!).
    cfg_changed = bytearray(cfg)
    cfg_changed[0x428] ^= 0x55
    rest = patch_screen.resolve_restore_source(
        flashed_app, bl, bak_dir, source_mode='backup', default_backup_dir=bak_dir,
        dev_serial='SN2', allow_unknown_bootloader=False, config=bytes(cfg_changed),
    )
    assert rest.target is None and rest.source_kind == 'local_backup' and rest.stock_app == custom_bytes
    restore_img = patch_screen._build_restore_image(rest.stock_app, flashed_app, rest.target)
    assert restore_img + b'\xff' * (patch.APP_SIZE - len(restore_img)) == custom_bytes
    #    - Explicit `source_mode='unpatch'` restores the official baseline cleanly.
    rest_unpatch = patch_screen.resolve_restore_source(
        flashed_app, bl, tmp_path / 'unpatch_out', source_mode='unpatch', default_backup_dir=bak_dir,
        dev_serial='SN2', allow_unknown_bootloader=False, config=bytes(cfg_changed),
    )
    assert rest_unpatch.source_kind == 'flash_unpatch' and rest_unpatch.stock_app == factory_bytes

    # 6. Simultaneous tampering of BOTH app.bin AND backup_meta.json/sha256.json (or swapping with official factory!)
    #    MUST fail against the independent trusted registry!
    tampered_dir = tmp_path / 'tampered_custom'
    shutil.copytree(bak_dir, tampered_dir)
    bad_custom = _make_synthetic_aula_stock(factory_bytes, b'V1.0.9 Dec 01 2026 09:00:00')
    (tampered_dir / 'app_8000_7F000.bin').write_bytes(bad_custom)
    new_hash = patch.digest(bad_custom)
    for mf in ('sha256.json', 'backup_meta.json'):
        doc = json.loads((tampered_dir / mf).read_text(encoding='utf-8'))
        (doc['sha256'] if mf == 'backup_meta.json' else doc)['app_8000_7F000.bin'] = new_hash
        (tampered_dir / mf).write_text(json.dumps(doc), encoding='utf-8')
    with pytest.raises(ValueError, match='可信登记簿'):
        patch_screen.verify_backup_dir_any(tampered_dir, expected_bootloader=bl, expected_serial='SN2', allow_custom_stock=True)

    # Replacing a registered custom_stock backup directory with an official factory image is ALSO caught!
    swap_dir = tmp_path / 'opt_c_bak_swap'
    swap_dir, _ = patch_screen.ensure_verified_backup(swap_dir, bl, custom_bytes, cfg, None, device_serial='SN2')
    (swap_dir / 'app_8000_7F000.bin').write_bytes(factory_bytes)
    fac_hash = patch.digest(factory_bytes)
    for mf in ('sha256.json', 'backup_meta.json'):
        doc = json.loads((swap_dir / mf).read_text(encoding='utf-8'))
        (doc['sha256'] if mf == 'backup_meta.json' else doc)['app_8000_7F000.bin'] = fac_hash
        (swap_dir / mf).write_text(json.dumps(doc), encoding='utf-8')
    with pytest.raises(ValueError, match='首次可信登记记录不一致'):
        patch_screen.verify_backup_dir_any(swap_dir, expected_bootloader=bl, allow_custom_stock=True)

    # 7. Corrupted or structurally invalid custom_stock_registry.json MUST fail closed (never overwrite history)!
    reg_path = patch_screen._custom_stock_registry_path()
    saved_reg = reg_path.read_text(encoding='utf-8')
    for bad_payload in (
        '{broken_json',
        json.dumps({'format': 2, 'entries': []}),
        json.dumps({'format': 1, 'entries': [{'backup_dir': str(bak_dir), 'app_sha256': 'not_a_sha', 'config_sha256': ''}]}),
    ):
        reg_path.write_text(bad_payload, encoding='utf-8')
        with pytest.raises(ValueError, match='可信登记簿'):
            patch_screen._record_custom_stock_registry(tmp_path / 'x', bl, custom_bytes, cfg, custom_build, 'SN3')
        assert reg_path.read_text(encoding='utf-8') == bad_payload
    reg_path.write_text(saved_reg, encoding='utf-8')

    # 8. Shared UB32 serial (both single-backup identical/different Config AND multi-backup) MUST refuse auto-restore!
    multi_root = tmp_path / 'multi'
    default_dir = multi_root / 'bak'
    custom_a = custom_bytes
    custom_b = _make_synthetic_aula_stock(factory_bytes, b'V1.0.3 Sep  5 2026 11:00:00')
    dir_a, _ = patch_screen.ensure_verified_backup(default_dir, bl, custom_a, cfg, None, device_serial='UB32')
    assert dir_a == default_dir
    # Single UB32 custom_stock backup on disk + Keyboard B with IDENTICAL Config OR different Config: BOTH refused!
    for kb_cfg in (cfg, bytes(cfg_changed)):
        with pytest.raises(ValueError, match='自动模式不会静默选择自定义原厂备份'):
            patch_screen.resolve_restore_source(
                flashed_app, bl, default_dir, source_mode='auto', default_backup_dir=default_dir,
                dev_serial='UB32', allow_unknown_bootloader=False, config=kb_cfg,
            )
        # Non-default `--backup` in `auto` mode ALSO refused for custom_stock!
        with pytest.raises(ValueError, match='无法在自动模式中唯一确认'):
            patch_screen.resolve_restore_source(
                flashed_app, bl, default_dir, source_mode='auto', default_backup_dir=multi_root / 'other_default',
                dev_serial='UB32', allow_unknown_bootloader=False, config=kb_cfg,
            )
    # Two distinct custom_stock backups sharing UB32: still refused in auto, explicit backup works for each!
    dir_b, _ = patch_screen.ensure_verified_backup(multi_root / 'bak_kb_b', bl, custom_b, cfg, None, device_serial='UB32')
    assert dir_b.is_dir()
    with pytest.raises(ValueError, match='自动模式不会静默选择自定义原厂备份'):
        patch_screen.resolve_restore_source(
            flashed_app, bl, default_dir, source_mode='auto', default_backup_dir=default_dir,
            dev_serial='UB32', allow_unknown_bootloader=False, config=cfg,
        )
    rest_b = patch_screen.resolve_restore_source(
        flashed_app, bl, dir_b, source_mode='backup', default_backup_dir=default_dir,
        dev_serial='UB32', allow_unknown_bootloader=False, config=bytes(cfg_changed),
    )
    assert rest_b.stock_app == custom_b


def test_build_string_ordering_and_downgrade_guard():
    """Same-day/older builds may move forward to cloud baseline; newer or unparseable builds fail closed."""
    base = 'V1.0.3 Sep  6 2026 20:47:09'
    assert patch_screen.parse_build_string(base) is not None
    assert patch_screen.parse_build_string('未知原厂版本') is None

    assert patch_screen.is_newer_than_baseline('V1.0.2 Aug 15 2026 10:00:00', base) is False
    assert patch_screen.is_newer_than_baseline('V1.0.3 Sep  5 2026 23:59:59', base) is False
    assert patch_screen.is_newer_than_baseline('V1.0.3 Sep  6 2026 23:18:16', base) is False  # same day
    assert patch_screen.is_newer_than_baseline('V1.0.3 Sep  7 2026 00:00:01', base) is True
    assert patch_screen.is_newer_than_baseline('V1.0.3 Nov 11 2026 00:21:02', base) is True
    assert patch_screen.is_newer_than_baseline('V1.0.4 Aug  1 2026 00:00:00', base) is True
    assert patch_screen.is_newer_than_baseline('invalid-banner', base) is True


def test_restore_blocks_cross_version_downgrade_and_preserves_intact_custom_stock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    """Regression: restoring with an older local official backup MUST NOT downgrade a newer/unknown stock device."""
    monkeypatch.setenv('NEOS75_HOME', str(tmp_path / 'home'))
    bl, factory_bytes, cfg = _factory_boot_and_app()
    factory_target = patch.TARGETS[0]
    old_bak = tmp_path / 'backup'
    patch_screen.ensure_verified_backup(old_bak, bl, factory_bytes, cfg, factory_target, device_serial='UB32')

    newer_build = 'V1.0.4 Dec 20 2026 12:00:00'
    newer_stock = _make_synthetic_aula_stock(factory_bytes, newer_build.encode('ascii'), extend_past_release=True)

    # 1. Auto and unpatch modes detect intact unknown stock immediately -> device_stock (zero write / already_stock).
    for mode in ('auto', 'unpatch'):
        plan = patch_screen.resolve_restore_source(
            newer_stock, bl, old_bak, source_mode=mode, default_backup_dir=old_bak,
            dev_serial='UB32', allow_unknown_bootloader=False, config=cfg,
        )
        assert plan.source_kind == 'device_stock' and plan.device_state == 'custom_stock'
        assert plan.stock_app == newer_stock and plan.backup_dir is None
        assert plan.build_string == newer_build and plan.device_build_string == newer_build

    # 2. Explicit backup (or non-default auto --backup) pointing at an OLDER official backup MUST be refused!
    with pytest.raises(ValueError, match='已拒绝跨版本覆盖'):
        patch_screen.resolve_restore_source(
            newer_stock, bl, old_bak, source_mode='backup', default_backup_dir=old_bak,
            dev_serial='UB32', allow_unknown_bootloader=False, config=cfg,
        )
    with pytest.raises(ValueError, match='已拒绝跨版本覆盖'):
        patch_screen.resolve_restore_source(
            newer_stock, bl, old_bak, source_mode='auto', default_backup_dir=tmp_path / 'other_default',
            dev_serial='UB32', allow_unknown_bootloader=False, config=cfg,
        )

    # 3. Same-image custom_stock backup is accepted cleanly (matches device -> already_stock).
    same_bak = tmp_path / 'same_custom_bak'
    patch_screen.ensure_verified_backup(
        same_bak, bl, newer_stock, cfg, None, device_serial='UB32', build_string=newer_build,
    )
    same_plan = patch_screen.resolve_restore_source(
        newer_stock, bl, same_bak, source_mode='backup', default_backup_dir=old_bak,
        dev_serial='UB32', allow_unknown_bootloader=False, config=cfg,
    )
    assert same_plan.source_kind == 'local_backup' and same_plan.stock_app == newer_stock

    # 4. Known official stock device MUST refuse overwriting with a different custom_stock backup!
    with pytest.raises(ValueError, match='已拒绝跨构建恢复'):
        patch_screen.resolve_restore_source(
            factory_bytes, bl, same_bak, source_mode='backup', default_backup_dir=old_bak,
            dev_serial='UB32', allow_unknown_bootloader=False, config=cfg,
        )

    # 5. Corrupted/unknown flash (invalid DFU CRC) with a newer banner MUST refuse auto AND refuse mismatched official backup!
    corrupt_newer = bytearray(newer_stock)
    corrupt_newer[0x2000] ^= 0xFF
    with pytest.raises(ValueError, match='无法识别设备当前固件版本'):
        patch_screen.resolve_restore_source(
            bytes(corrupt_newer), bl, old_bak, source_mode='auto', default_backup_dir=old_bak,
            dev_serial='UB32', allow_unknown_bootloader=False, config=cfg,
        )
    with pytest.raises(ValueError, match='已拒绝跨版本恢复'):
        patch_screen.resolve_restore_source(
            bytes(corrupt_newer), bl, old_bak, source_mode='backup', default_backup_dir=old_bak,
            dev_serial='UB32', allow_unknown_bootloader=False, config=cfg,
        )
    # Matching custom_stock backup CAN still repair that corrupted flash!
    repair_plan = patch_screen.resolve_restore_source(
        bytes(corrupt_newer), bl, same_bak, source_mode='backup', default_backup_dir=old_bak,
        dev_serial='UB32', allow_unknown_bootloader=False, config=cfg,
    )
    assert repair_plan.source_kind == 'local_backup' and repair_plan.stock_app == newer_stock

    # 6. End-to-end --gui-json --restore on intact custom_stock with old official backup on disk -> already_stock, 0 writes!
    dev = SimpleNamespace(iSerialNumber=1, serial_number='UB32', bus=0, port_numbers=(1,), address=2)
    memory = bytearray(bl + newer_stock + cfg)
    writes: list[bytes] = []

    class RoSession:
        def read(self, addr, length): return bytes(memory[addr:addr + length])
        def close(self): pass

    monkeypatch.setattr(patch_screen, 'DEFAULT_BACKUP_DIR', old_bak)
    monkeypatch.setattr(patch_screen, 'ensure_aula_hub_closed', lambda: None)
    monkeypatch.setattr(patch_screen, 'pause_service', lambda: (None, None, None))
    monkeypatch.setattr(patch_screen, 'resume_service', lambda *_: None)
    monkeypatch.setattr(patch_screen, 'find_dfu_device', lambda: (None, dev))
    monkeypatch.setattr(patch_screen, 'open_dfu_with_driver_help', lambda: (None, dev, RoSession()))
    monkeypatch.setattr(patch_screen, 'write_image_with_recovery',
                        lambda *a, **kw: (writes.append(a[2]), pytest.fail('must not write!'))[0])
    monkeypatch.setattr(patch_screen.GuiBridge, '_read_loop', lambda self: None)
    out = io.StringIO()
    monkeypatch.setattr(sys, 'stdout', out)
    rc = patch_screen.main(['--gui-json', '--restore', '--backup', str(old_bak)])
    assert rc == 0 and not writes
    events = [json.loads(line) for line in out.getvalue().splitlines()]
    terminal = events[-1]
    assert terminal['type'] == 'done' and terminal['mode'] == 'already_stock'
    assert terminal['sectors'] == 0 and terminal['backup_dir'] is None
    assert terminal['device_build_string'] == newer_build and terminal['build_string'] == newer_build
    assert not any(e['type'] == 'prompt' for e in events)


@pytest.mark.skipif(not shutil.which('node'), reason='requires Node for Electron IPC contract')
def test_electron_open_zadig_ipc_uses_bundled_cwd_and_handles_uac_cancel():
    script = r"""
const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const path = require('node:path');
const vm = require('node:vm');
const handlers = new Map();
const frame = {};
const winStub = { isDestroyed: () => false, webContents: { mainFrame: frame, send() {} } };
let bundledExists = true;
const externalUrls = [];
const spawns = [];
function spawn(cmd, args, opts) {
  const proc = Object.assign(new EventEmitter(), { stderr: new EventEmitter() });
  spawns.push({ cmd, args: Array.from(args), env: opts.env, proc });
  return proc;
}
const app = { requestSingleInstanceLock: () => false, quit() {} };
const shell = { openExternal: url => { externalUrls.push(url); return Promise.resolve(); } };
const fs = {
  existsSync: p => (String(p).endsWith('zadig-2.9.exe') ? bundledExists : true),
  mkdirSync() {},
};
const modules = {
  electron: { app, shell, ipcMain: { handle: (k, f) => handlers.set(k, f) } },
  fs,
  child_process: { spawn },
};
const ctx = vm.createContext({
  require: k => modules[k] || require(k),
  __dirname: path.resolve('app'),
  winStub,
  process: { platform: 'win32', argv: [], env: { NEOS75_HOME: 'home' } },
});
vm.runInContext(require('node:fs').readFileSync('app/main.js', 'utf8') + '\nwin = winStub;', ctx);

(async () => {
  const openZadig = (senderFrame = frame) => handlers.get('open-zadig')({ senderFrame });
  assert.equal((await openZadig({})).ok, false);

  // Bundled launch sets working directory env var and blocks concurrent launches until exit.
  const p1 = openZadig();
  assert.equal(spawns.length, 1);
  assert.equal(spawns[0].cmd, 'powershell.exe');
  assert.equal(spawns[0].env.NEOS75_ZADIG_EXE, path.join(path.resolve('.'), 'tools', 'zadig-2.9.exe'));
  assert.equal(spawns[0].env.NEOS75_ZADIG_DIR, path.join(path.resolve('.'), 'tools'));
  const busy = await openZadig();
  assert.equal(busy.ok, false);
  assert.equal(busy.busy, true);
  spawns[0].proc.emit('exit', 0);
  assert.deepEqual({ ...(await p1) }, { ok: true, bundled: true, exited: true });

  // UAC cancel (exit code 1223) returns canceled: true without auto-continuing.
  const p2 = openZadig();
  spawns[1].proc.emit('exit', 1223);
  const r2 = await p2;
  assert.equal(r2.ok, false);
  assert.equal(r2.canceled, true);

  // When bundled zadig is absent, fall back to opening official website.
  bundledExists = false;
  const r3 = await openZadig();
  assert.deepEqual({ ...r3 }, { ok: true, bundled: false });
  assert.deepEqual(externalUrls, ['https://zadig.akeo.ie/']);
})().catch(e => { console.error(e); process.exit(1); });
"""
    subprocess.run(['node', '-e', script], cwd=REPO, check=True)

