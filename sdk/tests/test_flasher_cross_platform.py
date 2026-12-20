"""Offline DFU tests. Every transport is a fake, including enumeration and open."""
import array
import ctypes
import errno
import io
import json
import os
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
import struct
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from neos75screen import transport

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'tools'))
import build_app
import dfu_ops
import enter_dfu
import flash
import make_patch
import patch_screen

_TEST_MUTEX_SUFFIX = f'-test-flasher-{os.getpid()}'


@pytest.fixture(autouse=True)
def offline(tmp_path, monkeypatch):
    monkeypatch.setenv('NEOS75_HOME', str(tmp_path))
    monkeypatch.setenv('HOME', str(tmp_path / 'profile'))
    monkeypatch.setenv('USERPROFILE', str(tmp_path / 'profile'))
    monkeypatch.setenv('APPDATA', str(tmp_path / 'appdata'))
    # Real kernel locking, isolated from the desktop and concurrent test workers.
    if os.name == 'nt':
        acquire = dfu_ops.acquire_win_mutex
        monkeypatch.setattr(dfu_ops, 'acquire_win_mutex',
                            lambda name, timeout_ms: acquire(name + _TEST_MUTEX_SUFFIX, timeout_ms))
    else:
        monkeypatch.setattr(dfu_ops.tempfile, 'gettempdir', lambda: str(tmp_path))
    monkeypatch.setattr(transport, '_hidapi', lambda: pytest.fail('unexpected real HID'))
    monkeypatch.setattr(patch_screen, 'find_dfu_device', lambda: pytest.fail('unexpected real USB'))
    monkeypatch.setattr(patch_screen, 'screen_driver_mismatch', lambda: None)
    monkeypatch.setattr(patch_screen.screen_driver, 'bind', lambda mode: pytest.fail('unexpected driver install'))


def device(**updates):
    fields = dict(idVendor=0x5542, idProduct=0x1000, _ctx=SimpleNamespace(dev=1),
                  iSerialNumber=1, serial_number='UB32', bus=0, port_numbers=(1, 3), address=7)
    return SimpleNamespace(**(fields | updates))


class USB:
    def __init__(self, config):
        self.config = config
        self.calls = []
        self.state = 2
        self.address = 0
        self.memory = bytearray(0x80000)
        self.fail_data = 0
        self.get_configuration = lambda handle: self.config
        interface = bytes.fromhex('09 04 00 00 00 fe 01 02 02')
        alt = interface[:3] + b'\x01' + interface[4:]
        body = interface + flash.FUNC + alt + flash.FUNC
        self.descriptors = {
            0x100: bytes.fromhex('12 01 00 02 00 00 00 40 42 55 00 10 00 01 00 01 00 01'),
            0x200: bytes([9, 2, 9 + len(body), 0, 1, 1, 0, 0x80, 50]) + body,
        }
        for i, text in [(1, 'UBEST DFU Screen Firmware Update'), (2, flash.MEMORY_NAME)]:
            raw = text.encode('utf-16-le')
            self.descriptors[0x300 + i] = bytes([len(raw) + 2, 3]) + raw

    def open_device(self, dev):
        self.calls.append('open')
        return object()

    def close_device(self, handle):
        self.calls.append('close')

    def claim_interface(self, handle, interface):
        assert interface == 0
        self.calls.append('claim')

    def release_interface(self, handle, interface):
        self.calls.append('release')

    def set_configuration(self, handle, config):
        assert config == 1 and self.config == 0
        self.calls.append('set')
        self.config = config

    def ctrl_transfer(self, handle, kind, request, value, index, buf, timeout):
        if (kind, request) == (0x80, 8):
            assert (value, index, len(buf)) == (0, 0, 1)
            self.calls.append('get')
            buf[0] = self.config
        elif (kind, request) == (0x80, 6):
            assert index == (0x409 if value >> 8 == 3 else 0)
            self.calls.append(value)
            buf[:] = array.array('B', self.descriptors[value][:len(buf)])
        else:
            assert index == 0 and self.config == 1 and 'claim' in self.calls
            if (kind, request) == (0xa1, 3):
                buf[4] = self.state
            elif (kind, request) == (0xa1, 2):
                addr = self.address + (value - 2) * flash.SECTOR
                buf[:] = array.array('B', self.memory[addr:addr + len(buf)])
                self.state = 9
            elif (kind, request) == (0x21, 6):
                self.state = 2
            elif (kind, request) == (0x21, 1):
                if not buf:
                    assert dfu_ops.remaining_reboot_silence() > 0
                    self.calls.append('manifest')
                    self.state = 8
                elif value == 0:
                    addr, = struct.unpack_from('<I', buf, 1)
                    if buf[0] == 0x41:
                        self.calls.append('erase')
                        self.memory[addr:addr + flash.SECTOR] = b'\xff' * flash.SECTOR
                        self.memory[0x7f00:0x7f10] = flash.TRIAL_ROW_ACTIVE
                    else:
                        assert buf[0] == 0x21
                        self.address = addr
                    self.state = 5
                else:
                    assert value == 2 and len(buf) == flash.SECTOR
                    if self.fail_data:
                        self.fail_data -= 1
                        raise OSError(errno.EIO, 'fake transfer failure')
                    self.memory[self.address:self.address + len(buf)] = bytes(buf)
                    self.state = 5
            else:
                pytest.fail(f'unexpected control transfer {(kind, request, value)}')
        return len(buf)


class PairedUSB(USB):
    """Use the real Gate, Session, readback and rollback paths on two independent byte arrays."""
    def __init__(self, external, fault=None):
        super().__init__(1)
        self.external = bytearray(external)
        self.fault = fault
        self.erases = []

    def ctrl_transfer(self, handle, kind, request, value, index, buf, timeout):
        if (kind, request) == (0x21, 1) and buf and value == 0 and buf[0] == 0x41:
            addr, = struct.unpack_from('<I', buf, 1)
            self.erases.append(addr)
            if addr >= flash.EXT_UI_BASE:
                offset = addr - flash.EXT_UI_BASE
                assert 0 <= offset <= len(self.external) - flash.SECTOR
                self.external[offset:offset + flash.SECTOR] = b'\xff' * flash.SECTOR
                self.state = 5
                return len(buf)
        if (kind, request) == (0x21, 1) and value == 2:
            if self.fault in ('ui', 'reopen') and self.address == flash.EXT_UI_BASE + flash.SECTOR:
                self.fault = 'disconnected' if self.fault == 'reopen' else None
                raise OSError('external write failed')
            if self.fault == 'app' and self.address == flash.BASE:
                self.fault = None
                raise OSError('internal write failed')
            if self.address >= flash.EXT_UI_BASE:
                offset = self.address - flash.EXT_UI_BASE
                self.external[offset:offset + len(buf)] = bytes(buf)
                self.state = 5
                return len(buf)
        if self.fault == 'disconnected':
            self.fault = None
            raise OSError('handle lost')
        if (kind, request) == (0xa1, 2) and self.address >= flash.EXT_UI_BASE:
            offset = self.address - flash.EXT_UI_BASE + (value - 2) * flash.SECTOR
            buf[:] = array.array('B', self.external[offset:offset + len(buf)])
            if self.fault == 'readback' and flash.BASE in self.erases:
                self.fault = None
                buf[0] ^= 1
            self.state = 9
            return len(buf)
        return super().ctrl_transfer(handle, kind, request, value, index, buf, timeout)


@pytest.mark.parametrize('fault', [None, 'ui', 'app', 'readback', 'reopen', 'tamper', 'unknown_tail', 'changed'])
def test_public_pair_backups_and_rollback(tmp_path, monkeypatch, fault):
    sha = patch_screen.digest

    def ui(name, body):
        source = make_patch.ui_pack_by_name(name)
        header = bytearray(source.banner.encode().ljust(0x90, b'\0'))
        struct.pack_into('<IIII', header, 0x40, 1, 0, len(header), len(body))
        header[0x50:0x54] = b'/bin'
        data = bytes(header) + body
        return replace(source, payload_bytes=len(data), payload_sha256=sha(data)), data

    new, public = ui('ui_20260615', b'P' * 6200)
    old, private = ui('ui_20261111', b'B' * 3200)
    monkeypatch.setattr(make_patch, 'UI_PACKS', (new, old))
    plan = flash.ExternalUiPlan(public)
    snapshot = private.ljust(flash.SECTOR, b'\xff') + plan.padded[flash.SECTOR:]
    usb = PairedUSB(snapshot, fault)
    boot = bytearray(flash.BASE)
    boot[0x7f00:0x7f10] = flash.TRIAL_ROW_CLEARED
    vector = struct.pack('<II', 0x20001000, flash.BASE + 1)
    app = (vector + b'public').ljust(make_patch.APP_SIZE, b'\xff')
    stock = (vector + b'november').ljust(make_patch.APP_SIZE, b'\xff')
    usb.memory[:flash.LIMIT] = bytes(boot) + stock
    config = bytes(usb.memory[flash.LIMIT:])
    targets = [replace(t, sha256=sha(stock if t.name == 'beta_20261111_0021' else app))
               for t in make_patch.TARGETS]
    monkeypatch.setattr(make_patch, 'TARGETS', targets)
    dev = device()
    reopen = Mock(return_value=(usb, dev))
    monkeypatch.setattr(patch_screen, 'find_dfu_device', reopen)
    session = flash.Session(usb, dev, allow_ext_ui_read=True)
    session.validate()
    if fault == 'unknown_tail':
        usb.external[-1] = 1
        with pytest.raises(ValueError, match='未知数据'):
            patch_screen.snapshot_public_pair(session, tmp_path, app, plan, old)
        assert not usb.erases
        session.close()
        return
    pair = patch_screen.snapshot_public_pair(session, tmp_path, app, plan, old)
    session.close()
    assert pair.snapshot.read_bytes() == snapshot
    if fault == 'tamper':
        pair.snapshot.write_bytes(snapshot[:-1] + b'x')
    if fault == 'changed':
        usb.external[-1] ^= 1

    def write():
        return patch_screen.write_image_with_recovery(usb, dev, app[:4096], stock[:4096], bytes(boot),
                                                       tmp_path, pair=pair)

    if fault in ('tamper', 'changed'):
        with pytest.raises(ValueError):
            write()
        assert not usb.erases
        return
    if fault:
        with pytest.raises(RuntimeError, match='已自动恢复原厂'):
            write()
        assert usb.external == snapshot and usb.memory[flash.BASE:flash.LIMIT] == stock
    else:
        assert write().reboot_triggered
        assert usb.external == plan.padded and usb.memory[flash.BASE:flash.LIMIT] == app
    assert reopen.call_count == int(fault == 'reopen')
    assert usb.calls.count('manifest') == 1
    assert usb.memory[flash.LIMIT:] == config
    assert set(usb.erases) == {*plan.sectors, flash.BASE}


@pytest.mark.parametrize('flag', ['--yes', '--force', '--allow-unknown-bootloader', '--allow-unapproved-build',
                                  '--allow-unregistered-patch', '--gui-json', '--expect-dfu', '--dry-run'])
@pytest.mark.parametrize('mode', [('--restore-source', 'public-pair'), ('--return-beta-v6', 'pre')])
def test_public_pair_requires_live_identification_and_confirmation(flag, mode):
    with pytest.raises(SystemExit) as result:
        patch_screen.main(['--restore', *mode, flag])
    assert result.value.code == 2


@pytest.mark.parametrize('args', [[], ['--restore', '--restore-source', 'public-pair'],
                                   ['--restore', '--release-version', '6']])
def test_return_beta_requires_explicit_unambiguous_restore(args):
    with pytest.raises(SystemExit) as result:
        patch_screen.main([*args, '--return-beta-v6', 'pre'])
    assert result.value.code == 2


@pytest.mark.parametrize('initial', [0, 1])
def test_prepare_and_write(initial):
    usb = USB(initial)
    plan = flash.Plan(struct.pack('<II', 0x20002000, flash.BASE + 1))
    session = flash.Session(usb, device(), plan, allow_config_prepare=True)
    assert session.gate.config_prepared == (initial == 0)
    if initial == 1:
        assert usb.calls == ['open', 'get', 'claim']
    else:
        assert set(usb.descriptors).issubset(usb.calls[:usb.calls.index('set')])
        assert usb.calls[-3:] == ['set', 'get', 'claim']
    session.validate()
    with pytest.raises(ValueError, match='SET_CONFIGURATION'):
        session.gate.prepare_configuration(0)
    session.write()
    session.close()
    assert usb.calls.count('set') == 1 - initial
    assert usb.calls.count('erase') == usb.calls.count('manifest') == 1


@pytest.mark.parametrize('fault', ['config2', 'get_error', 'conflict', 'vendor', 'product_id', 'count', 'product',
                                   'value', 'interface', 'map', 'func', 'set_error', 'readback'])
def test_configuration_faults_close_before_claim_or_erase(fault):
    usb = USB(2 if fault == 'config2' else 0)
    invalid = {'vendor': (0x100, 8), 'product_id': (0x100, 10), 'count': (0x100, 17),
               'product': (0x301, 2), 'value': (0x200, 5), 'interface': (0x200, 14),
               'map': (0x302, 2), 'func': (0x200, 20)}
    if fault in invalid:
        descriptor, offset = invalid[fault]
        raw = bytearray(usb.descriptors[descriptor])
        raw[offset] ^= 1
        usb.descriptors[descriptor] = bytes(raw)
    elif fault == 'get_error':
        usb.ctrl_transfer = Mock(side_effect=OSError(errno.EBUSY, 'busy'))
    elif fault == 'conflict':
        usb.get_configuration = lambda handle: 1
    elif fault in ('set_error', 'readback'):
        def set_config(handle, value):
            usb.calls.append('set')
            if fault == 'set_error':
                raise OSError('injected set failure')
        usb.set_configuration = set_config
    with pytest.raises((ValueError, OSError)):
        flash.Session(usb, device(), allow_config_prepare=True)
    assert usb.calls[-1] == 'close'
    assert 'claim' not in usb.calls and 'erase' not in usb.calls
    assert usb.calls.count('set') == int(fault in ('set_error', 'readback'))


def test_gate_exact_setup_and_default_session():
    usb = USB(1)
    s = flash.Session(usb, device())
    assert usb.calls == ['open', 'claim']
    assert s.gate.authorize(True, 8, 0, 1) == (0x80, 0)
    for args in [(True, 8, 1, 1), (True, 8, 0, 2), (False, 8, 0, b''), (False, 9, 1, b'')]:
        with pytest.raises(ValueError):
            s.gate.authorize(*args)
    with pytest.raises(ValueError):
        s.gate.prepare_configuration(0)
    s.close()


def test_rollback_reuses_handle_without_setting_configuration(tmp_path, monkeypatch):
    usb = USB(1)
    usb.memory[0x7f00:0x7f10] = flash.TRIAL_ROW_CLEARED
    boot = bytes(usb.memory[:flash.BASE])
    stock = struct.pack('<II', 0x20001000, flash.BASE + 1) + b'stock'
    usb.fail_data = 1
    monkeypatch.setattr(sys, 'platform', 'darwin')
    with pytest.raises(RuntimeError, match='已自动恢复原厂'):
        patch_screen.write_image_with_recovery(usb, device(), stock + b'patch', stock, boot, tmp_path)
    assert usb.calls.count('erase') == 2 and 'set' not in usb.calls
    assert usb.calls.count('open') == usb.calls.count('manifest') == 1
    assert usb.memory[flash.BASE:flash.BASE + flash.SECTOR] == flash.Plan(stock).padded
    usb.config = 0
    with pytest.raises(ValueError, match='configuration changed'):
        patch_screen._write_session(usb, device(), flash.Plan(stock))
    assert 'set' not in usb.calls


def test_cross_process_mutex_and_silence(tmp_path):
    env = dict(os.environ, PYTHONPATH=str(ROOT / 'tools'), TMPDIR=str(tmp_path))
    script = f"""import dfu_ops, os
if os.name == 'nt':
    acquire = dfu_ops.acquire_win_mutex
    dfu_ops.acquire_win_mutex = lambda name, timeout_ms: acquire(name + {_TEST_MUTEX_SUFFIX!r}, timeout_ms)
with dfu_ops.FlashMutex():
    dfu_ops.record_reboot_silence(20)
    os._exit(0)
"""
    with dfu_ops.FlashMutex():
        marker = tmp_path / 'flashing.lock'
        assert json.loads(marker.read_text())['pid'] == os.getpid()
        other_env = dict(env, NEOS75_HOME=str(tmp_path / 'other-process'))
        blocked = subprocess.run([sys.executable, '-c', script], env=other_env, capture_output=True)
        assert blocked.returncode != 0 and not (tmp_path / 'reboot_silence.json').exists()
        assert json.loads(marker.read_text())['pid'] == os.getpid()
    subprocess.run([sys.executable, '-c', script], check=True, env=env)
    assert 0 < dfu_ops.remaining_reboot_silence() <= 20
    with dfu_ops.FlashMutex():
        assert json.loads(marker.read_text())['pid'] == os.getpid()
        with pytest.raises(RuntimeError, match='静默'):
            enter_dfu.unique_screen_path()
    assert not marker.exists()
    from neos75screen.service.engine import _flash_lock_active
    assert _flash_lock_active(tmp_path)


def test_darwin_entry_version_and_opaque_path(monkeypatch, capsys):
    if os.name == 'nt':  # POSIX locking is covered by the native cross-process test.
        monkeypatch.setattr(dfu_ops, 'FlashMutex', lambda: nullcontext())
    monkeypatch.setattr(sys, 'platform', 'darwin')
    path = b'#Mac/opaque\xffCase'
    screens = [SimpleNamespace(path=path)]
    monkeypatch.setattr(transport, 'enumerate_screens', lambda: screens)
    dev = Mock()
    dev.write.return_value = 65
    dev.read.return_value = bytes(8) + b'FAKE'
    monkeypatch.setattr(transport, '_hidapi', lambda: SimpleNamespace(device=lambda: dev))
    enter_dfu.main(['--version'])
    assert capsys.readouterr().out.splitlines() == ['FAKE', 'FAKE']
    enter_dfu.enter_dfu_via_hid(path)
    assert [c.args[0] for c in dev.write.call_args_list] == [
        bytes([0]) + enter_dfu.build(0x11, 1), bytes([0]) + enter_dfu.build(0x11, 2),
        bytes.fromhex('0013020000000078b7') + bytes(56)]
    assert dev.open_path.call_args.args == (path,)
    for pkt in [enter_dfu.ENTER[:-1], bytes(64), enter_dfu.ENTER[:-1] + b'X']:
        with pytest.raises(ValueError):
            enter_dfu.send(pkt)
    with pytest.raises(RuntimeError, match='唯一'):
        enter_dfu.enter_dfu_via_hid(path.upper())
    screens.append(SimpleNamespace(path=path.upper()))
    with pytest.raises(RuntimeError, match='2 个'):
        enter_dfu.main(['--enter'])
    assert dev.write.call_count == 3
    gui = patch_screen.GuiBridge(io.StringIO(), io.StringIO())
    gui.done('patch', 'ok', info={'path': path, 'flags': 127})
    assert json.loads(gui._out.getvalue())['info'] == {'flags': 127}


@pytest.mark.parametrize('changes', [{}, {'bus': None}, {'port_numbers': ()}, {'port_numbers': (3,)},
                                      {'address': 9}, {'serial_number': 'other'}])
def test_confirmation_reenumerates_physical_identity(changes, monkeypatch):
    monkeypatch.setattr(patch_screen, 'unique_screen_path', lambda: None)
    expected = dfu_ops.dfu_identity(device())
    assert expected == {'serial': 'UB32', 'bus': 0, 'ports': (1, 3), 'address': 7}
    current = device(**changes)
    monkeypatch.setattr(patch_screen, 'find_dfu_device', lambda: ('backend', current))
    if changes:
        with pytest.raises(RuntimeError):
            patch_screen.verify_confirmed_dfu_device(expected)
    else:
        patch_screen.verify_confirmed_dfu_device(expected)


@pytest.mark.parametrize('during_confirmation', [False, True])
def test_mixed_hid_and_dfu_blocks_before_read_or_erase(tmp_path, monkeypatch, during_confirmation):
    dev = device()
    monkeypatch.setattr(patch_screen, 'find_dfu_device', lambda: ('backend', dev))
    monkeypatch.setattr(patch_screen, 'unique_screen_path', lambda: b'other-screen')
    monkeypatch.setattr(patch_screen, 'open_dfu_with_driver_help', lambda: pytest.fail('must not open DFU'))
    monkeypatch.setattr(patch_screen, 'pause_service', lambda: (None, None, None))
    monkeypatch.setattr(patch_screen, 'ensure_aula_hub_closed', lambda: None)
    monkeypatch.setattr(dfu_ops, 'FlashMutex', Mock())
    with pytest.raises(RuntimeError, match='同时检测到'):
        if during_confirmation:
            patch_screen.verify_confirmed_dfu_device(dfu_ops.dfu_identity(dev))
        else:
            patch_screen.main(['--restore', '--backup', str(tmp_path)])


def test_dfu_resume_cannot_send_booted_screen_back_to_dfu(tmp_path, monkeypatch):
    monkeypatch.setattr(patch_screen, 'probe_dfu', lambda: (None, None, None))
    client = Mock()
    monkeypatch.setattr(patch_screen, 'pause_service', lambda: (client, 'waiting', 'old'))
    monkeypatch.setattr(patch_screen, 'ensure_aula_hub_closed', lambda: None)
    monkeypatch.setattr(patch_screen, 'probe_hid_screen', lambda: pytest.fail('do not open HID'))
    monkeypatch.setattr(dfu_ops, 'FlashMutex', Mock())
    args = ['--restore', '--expect-dfu', '--backup', str(tmp_path)]
    with pytest.raises(RuntimeError, match='已离开升级模式'):
        patch_screen.main(args)
    client.post.assert_not_called()
    with pytest.raises(SystemExit) as exc:
        patch_screen.main([*args, '--force'])
    assert exc.value.code == 2


def test_dfu_reappears_before_already_latest_result(tmp_path, monkeypatch):
    responses = iter([(None, None, None), (None, device(), None)])
    monkeypatch.setattr(patch_screen, 'probe_dfu', lambda: next(responses))
    client = Mock()
    monkeypatch.setattr(patch_screen, 'pause_service', lambda: (client, 'running', 'old'))
    monkeypatch.setattr(patch_screen, 'ensure_aula_hub_closed', lambda: None)
    monkeypatch.setattr(make_patch, 'prebuilt_ready', lambda: True)
    monkeypatch.setattr(patch_screen, 'probe_hid_screen', lambda: dict(
        model='screen', build='cloud', path='hid', realtime=True, flags=255,
        flags2=make_patch.RELEASE_FLAGS2, patch_version=make_patch.PATCH_VERSION))
    monkeypatch.setattr(dfu_ops, 'FlashMutex', Mock())
    with pytest.raises(RuntimeError, match='仍检测到 DFU'):
        patch_screen.main(['--backup', str(tmp_path)])
    client.post.assert_not_called()


def _release_info(version=6):
    return dict(path='private-hid-path', model='screen', build=make_patch.TARGETS[0].build_string,
                realtime=True, proto_version=2, patch_version=version, flags=255,
                flags2=0x43F if version == 6 else 0x3F)


def _live_status(version=6):
    caps = _release_info(version)
    build = caps.pop('build')
    dual = version == 6
    return {'runner': {'state': 'running'},
            'device': {'state': 'connected', 'session_id': 'private-session', 'build': build,
                       'capabilities': caps, 'dual_hid': {'active': dual, 'error': None},
                       'display_trace': {'seq': 9, 'stage': 'done', 'channel': 'dual' if dual else 'ba',
                                         'bytes': 9600, 'confirmed': 1, 'dual_confirmed': int(dual),
                                         'cache_confirmed': 2, 'first_ms': 650, 'first_error': None}}}


IDLE = {'runner': {'state': 'stopped'}, 'device': {'state': 'idle'}}


@pytest.mark.parametrize('runner, device_state, expected_start', [
    ('running', 'connected', 0), ('running', 'absent', 85),
    ('starting', 'connecting', 85), ('waiting', 'connecting', 85),
    ('waiting', 'connected', 85), ('error', 'idle', None), ('stopped', 'idle', None),
])
def test_already_latest_waits_before_starting_a_pending_runner(
        tmp_path, monkeypatch, runner, device_state, expected_start):
    from neos75screen.service.client import Client

    now = [0.]
    monkeypatch.setattr(patch_screen, 'time', SimpleNamespace(
        monotonic=lambda: now[0], sleep=lambda seconds: now.__setitem__(0, now[0] + seconds)))
    client = Mock()
    posts = []
    states = iter([{'runner': {'state': runner}, 'device': {'state': device_state, 'session_id': 'old'}}, IDLE, IDLE])
    client.get.side_effect = lambda *a, **kw: next(states, _live_status())
    client.post.side_effect = lambda path, **kw: posts.append((path, now[0]))
    monkeypatch.setattr(Client, 'discover', lambda **kwargs: client)
    monkeypatch.setattr(dfu_ops, 'FlashMutex', Mock())
    monkeypatch.setattr(patch_screen, 'ensure_aula_hub_closed', lambda: None)
    monkeypatch.setattr(patch_screen, 'active_upgrade_target', lambda: None)
    monkeypatch.setattr(make_patch, 'prebuilt_ready', lambda: True)
    monkeypatch.setattr(patch_screen, 'probe_dfu', lambda: (None, None, None))
    monkeypatch.setattr(patch_screen, 'unique_screen_path', lambda: _release_info()['path'])
    monkeypatch.setattr(patch_screen, 'probe_hid_screen', _release_info)
    monkeypatch.setattr(patch_screen, 'enter_dfu_via_hid', lambda **kw: pytest.fail('unexpected DFU entry'))
    assert patch_screen.main(['--backup', str(tmp_path)]) == 0
    if expected_start is None:
        assert not posts
    else:
        assert posts == [('/api/runner/stop', 0), ('/api/runner/start', expected_start)]
        assert now[0] >= expected_start + 10


@pytest.mark.parametrize('version, boot_at', [(5, 0), (6, 180)])
def test_verify_display_waits_without_opening_dfu_and_checks_a_new_session(
        monkeypatch, capsys, version, boot_at):
    from neos75screen.service.client import Client

    now = [0.]
    mutex, client = Mock(), Mock()
    starts, probes = [], []
    monkeypatch.setattr(patch_screen, 'time', SimpleNamespace(
        monotonic=lambda: now[0], sleep=lambda seconds: now.__setitem__(0, now[0] + seconds)))
    monkeypatch.setattr(sys, 'stdin', io.StringIO())
    monkeypatch.setattr(dfu_ops, 'FlashMutex', lambda: mutex)
    monkeypatch.setattr(Client, 'discover', lambda **kw: client)
    monkeypatch.setattr(patch_screen, 'ensure_aula_hub_closed', lambda: None)
    monkeypatch.setattr(patch_screen, 'probe_dfu', lambda: (None, device() if now[0] < boot_at else None, None))
    monkeypatch.setattr(patch_screen, 'unique_screen_path',
                        lambda: _release_info()['path'] if now[0] >= boot_at else None)
    for name in ('enter_dfu_via_hid', 'open_dfu_with_driver_help', 'write_image_with_recovery', 'ensure_toolchain_ready'):
        monkeypatch.setattr(patch_screen, name, lambda *a, **kw: pytest.fail('verification must not flash'))

    def probe():
        assert not mutex.acquire.return_value.release.called
        probes.append(now[0])
        return _release_info(version)

    def start(path, **kw):
        mutex.acquire.return_value.release.assert_called_once()
        assert path == '/api/runner/start'
        starts.append(now[0])

    def status(path, **kw):
        assert path == '/api/status'
        if not starts:
            return IDLE
        if now[0] - starts[0] < 85:
            return {'runner': {'state': 'waiting', 'error_code': 'SCREEN_BOOTING'}, 'device': {'state': 'connecting'}}
        result = _live_status(version)
        if version == 6:
            result['device']['session_id'] = 'faabddca903115ef'
        return result

    monkeypatch.setattr(patch_screen, 'probe_hid_screen', probe)
    client.post.side_effect = start
    client.get.side_effect = status
    assert patch_screen.main(['--gui-json', '--verify-display']) == 0
    assert probes == [boot_at + 20, boot_at + 85] and starts == [boot_at + 85]
    assert now[0] >= starts[0] + 85 + 10
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [e['step'] for e in events if e['type'] == 'step'] == [1, 2, 3, 4]
    assert {'reconnect', 'boot', 'trial', 'display'} <= {e.get('phase') for e in events}
    done = events[-1]
    assert done['type'] == 'done' and done['mode'] == 'verify' and done['display_verified']
    assert done['info']['patch_version'] == version and done['display']['dual_confirmed'] == int(version == 6)
    assert done['display']['session_id'] == ('faabddca903115ef' if version == 6 else None)
    assert done['display']['observed_s'] >= 10 and 'private-' not in json.dumps(events)
    first = next(e for e in events if e.get('phase') == 'first_frame')
    assert first['session_id'] == done['display']['session_id'] and first['first_ms'] == done['display']['first_ms']


@pytest.mark.parametrize('fault', [
    'stale', 'reconnect', 'removed', 'error', 'dual_error', 'dual_off', 'cache_only', 'missing_dual',
    'wrong_version', 'old_service', 'service_lost', 'already_running', 'fake', 'counter_reset',
])
def test_live_verification_rejects_unconfirmed_or_interrupted_display(monkeypatch, fault):
    now = [0.]
    monkeypatch.setattr(patch_screen, 'time', SimpleNamespace(
        monotonic=lambda: now[0], sleep=lambda seconds: now.__setitem__(0, now[0] + seconds)))
    client = Mock()

    def status(path, **kw):
        if not client.post.called and fault != 'already_running':
            return IDLE
        result = _live_status()
        dev = result['device']
        trace = dev['display_trace']
        if fault == 'stale':
            dev['session_id'] = 'old'
        elif fault == 'cache_only':
            trace.update(confirmed=0, dual_confirmed=0)
        elif fault == 'missing_dual':
            trace['dual_confirmed'] = 0
        elif fault == 'old_service':
            dev.pop('session_id')
        elif fault == 'fake':
            dev['fake'] = True
        elif now[0] >= 9.5:
            if fault == 'reconnect':
                dev['session_id'] = 'private-replacement'
            elif fault == 'removed':
                dev['state'] = 'absent'
            elif fault == 'error':
                trace['first_error'] = {'kind': 'private-detail'}
            elif fault == 'dual_error':
                dev['dual_hid']['error'] = 'private-detail'
            elif fault == 'dual_off':
                dev['dual_hid']['active'] = False
            elif fault == 'wrong_version':
                dev['capabilities']['patch_version'] = 5
            elif fault == 'service_lost':
                raise OSError('private-detail')
            elif fault == 'counter_reset':
                trace.update(confirmed=0, dual_confirmed=0)
        return result

    client.get.side_effect = status
    with pytest.raises(patch_screen.DisplayUnverified) as exc:
        patch_screen.verify_service_display(client, 'old', _release_info())
    assert 'private-' not in str(exc.value)
    assert [c.args[0] for c in client.post.call_args_list] == ([] if fault == 'already_running' else ['/api/runner/start'])
    if fault in ('cache_only', 'missing_dual'):
        assert '自定义页面' in str(exc.value) and now[0] >= 35


@pytest.mark.parametrize('option', ['--restore', '--force', '--yes', '--expect-dfu', '--dry-run', '--probe-json',
                                    '--dual-hid', '--allow-unapproved-build'])
def test_verify_display_is_separate_from_writing(option):
    with pytest.raises(SystemExit) as exc:
        patch_screen.main(['--verify-display', option])
    assert exc.value.code == 2


def test_verify_display_excludes_legacy_experiment_and_unknown_base():
    assert not patch_screen._supported_release(dict(_release_info(5), flags2=0x43F))
    assert not patch_screen._supported_release(dict(_release_info(), build='unknown'))


def test_verify_display_without_service_reports_error_before_usb(monkeypatch, capsys):
    monkeypatch.setattr(sys, 'stdin', io.StringIO())
    monkeypatch.setattr(dfu_ops, 'FlashMutex', Mock())
    monkeypatch.setattr(patch_screen, 'pause_service', lambda: (None, None, None))
    monkeypatch.setattr(patch_screen, 'ensure_aula_hub_closed', lambda: None)
    assert patch_screen.main(['--verify-display', '--gui-json']) == 1
    result = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert result['code'] == 'DISPLAY_UNVERIFIED' and '屏幕服务' in result['message']


@pytest.mark.parametrize('phase', ['reconnect', 'boot', 'trial', 'display'])
def test_cancel_verify_never_reflashes_or_stops_the_started_service(phase, monkeypatch, capsys):
    now = [0.]
    mock_lock = Mock()
    client = Mock()
    client.get.side_effect = lambda *args, **kw: _live_status() if client.post.called else IDLE
    monkeypatch.setattr(sys, 'stdin', io.StringIO())
    monkeypatch.setattr(patch_screen, 'time', SimpleNamespace(
        monotonic=lambda: now[0], sleep=lambda seconds: now.__setitem__(0, now[0] + seconds)))
    monkeypatch.setattr(dfu_ops, 'FlashMutex', lambda: mock_lock)
    monkeypatch.setattr(patch_screen, 'ensure_aula_hub_closed', lambda: None)
    monkeypatch.setattr(patch_screen, 'pause_service', lambda: (client, None, None))
    monkeypatch.setattr(patch_screen, 'probe_dfu', lambda: (None, device() if now[0] < 2 else None, None))
    monkeypatch.setattr(patch_screen, 'unique_screen_path',
                        lambda: _release_info()['path'] if now[0] >= 2 else None)
    monkeypatch.setattr(patch_screen, 'probe_hid_screen', _release_info)
    monkeypatch.setattr(patch_screen, 'enter_dfu_via_hid', lambda **kw: pytest.fail('DFU entry'))
    original_progress = patch_screen._emit_progress

    def cancel_on_progress(current, percent, detail=''):
        original_progress(current, percent, detail)
        if current == phase and (phase != 'display' or percent >= 50):
            patch_screen._GUI._cancel.set()

    monkeypatch.setattr(patch_screen, '_emit_progress', cancel_on_progress)
    assert patch_screen.main(['--verify-display', '--gui-json']) == 0
    result = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert result['mode'] == 'cancelled' and not result['display_verified']
    mock_lock.acquire.return_value.release.assert_called_once()
    assert [c.args[0] for c in client.post.call_args_list] == (['/api/runner/start'] if phase == 'display' else [])
    if phase == 'boot':
        assert dfu_ops.remaining_reboot_silence() > 0


def test_verify_display_accepts_fresh_foreground_only_on_a_single_channel_session(monkeypatch):
    now = [0.]
    client = Mock()
    monkeypatch.setattr(patch_screen, 'time', SimpleNamespace(
        monotonic=lambda: now[0], sleep=lambda seconds: now.__setitem__(0, now[0] + seconds)))

    def status(*args, **kwargs):
        if not client.post.called:
            return {'runner': {'state': 'error', 'error_code': 'SCREEN_UNSTABLE'}, 'device': {'state': 'idle'}}
        response = _live_status()
        response['device']['dual_hid']['active'] = False
        response['device']['display_trace'].update(
            dual_confirmed=0, confirmed=int(now[0] >= 7), channel='ba', cache=now[0] < 7)
        return response

    client.get.side_effect = status
    result = patch_screen.verify_service_display(client, 'old', _release_info())
    assert not result['dual_active'] and not result['dual_confirmed'] and now[0] >= 17


@pytest.mark.parametrize('case', ['dfu_after_hello', 'dfu_after_recheck', 'path', 'build', 'flags', 'silent'])
def test_trial_recheck_rejects_loss_or_changed_device(monkeypatch, case):
    now = [0.]
    first = dict(path=b'original', model='screen', build='V1.0.3 Sep  6 2026 20:47:09',
                 proto_version=2, patch_version=6, realtime=True, flags=255, flags2=0x43F)
    monkeypatch.setattr(patch_screen, 'time', SimpleNamespace(
        monotonic=lambda: now[0], sleep=lambda seconds: now.__setitem__(0, now[0] + seconds)))
    monkeypatch.setattr(patch_screen, 'unique_screen_path',
                        lambda: b'other' if case == 'path' and now[0] >= 10 else first['path'])
    second = dict(first)
    if case == 'flags':
        second['flags2'] = 0x3F
    if case == 'build':
        second['build'] = 'different'
    probe = Mock(return_value=None if case == 'silent' else second)
    monkeypatch.setattr(patch_screen, 'probe_hid_screen', probe)
    def dfu():
        present = case == 'dfu_after_hello' or (case == 'dfu_after_recheck' and probe.called)
        return None, device() if present else None, None
    monkeypatch.setattr(patch_screen, 'probe_dfu', dfu)
    with pytest.raises(RuntimeError, match='3 分钟'):
        patch_screen.observe_release_startup(first, first['build'])
    assert probe.call_count == (0 if case in ('dfu_after_hello', 'path') else 1)
    assert now[0] == (10 if case == 'path' else patch_screen.RELEASE_OBSERVE_S)


@pytest.mark.parametrize(('code', 'kind'), [(errno.EBUSY, 'busy'), (errno.EACCES, 'access'),
                                            (errno.EPERM, 'access'), (errno.ENODEV, 'disconnected'),
                                            (errno.ENOENT, 'disconnected'), (errno.ENOTSUP, 'other')])
def test_open_error_classification(code, kind):
    got, hint = dfu_ops.classify_dfu_open_error(OSError(code, ''), 'darwin')
    assert got == kind and 'Zadig' not in hint
    error = NotImplementedError()
    assert dfu_ops.classify_dfu_open_error(error, 'win32')[0] == 'driver_missing'
    assert dfu_ops.classify_dfu_open_error(error, 'darwin')[0] == 'other'


def test_windows_dfu_problem_only_uses_present_exact_usb_devices(monkeypatch):
    cm = Mock()
    monkeypatch.setattr(ctypes, 'WinDLL', lambda name: cm, raising=False)
    target = r'USB\VID_5542&PID_1000'
    ids = [r'USB\VID_5542&PID_0001\SCREEN', r'HID\VID_5542&PID_1000\KB',
           target + r'0\OTHER', target + r'&MI_00\INTERFACE']

    def size(length, name, flags):
        assert name == target and flags == 0x101  # enumerator + present, no phantom devices
        length._obj.value = 512
        return 0

    def fill(name, buf, length, flags):
        assert name == target and flags == 0x101
        if cm.CM_Get_Device_ID_ListW.call_count == 1:
            return 0x1A  # CR_BUFFER_SMALL during re-enumeration
        data = '\0'.join(ids) + '\0\0'
        buf[:len(data)] = data
        return 0

    def status(flags, problem, node, reserved):
        flags._obj.value = 0x400
        problem._obj.value = 28
        return 0

    cm.CM_Get_Device_ID_List_SizeW.side_effect = size
    cm.CM_Get_Device_ID_ListW.side_effect = fill
    cm.CM_Locate_DevNodeW.return_value = 0
    cm.CM_Get_DevNode_Status.side_effect = status
    assert dfu_ops.windows_dfu_problem() is None
    cm.CM_Locate_DevNodeW.assert_not_called()
    ids.append(target.lower() + r'\ABC')
    assert dfu_ops.windows_dfu_problem() == 28
    assert cm.CM_Locate_DevNodeW.call_args.args[1:] == (ids[-1], 0)
    cm.CM_Locate_DevNodeW.return_value = 0x0D  # removed during enumeration
    assert dfu_ops.windows_dfu_problem() is None
    ids.append(target + r'\DEF')
    with pytest.raises(ValueError, match='2 个 DFU'):
        dfu_ops.windows_dfu_problem()


def test_windows_normal_screen_driver_only_matches_present_physical_device(monkeypatch):
    from neos75screen import _windows_usb as usb
    monkeypatch.setattr(sys, 'platform', 'win32')
    cm = Mock()
    monkeypatch.setattr(ctypes, 'WinDLL', lambda name: cm, raising=False)
    target = r'USB\VID_5542&PID_0001'
    ids = [target + r'&MI_01\BULK', r'USB\VID_5542&PID_1000\DFU',
           r'USB\VID_1EA7&PID_4884&MI_01\KB', target + r'0\OTHER']

    def size(length, name, flags):
        assert name == target and flags == 0x101
        length._obj.value = 512
        return 0

    def fill(name, buf, length, flags):
        data = '\0'.join(ids) + '\0\0'
        buf[:len(data)] = data
        return 0

    cm.CM_Get_Device_ID_List_SizeW.side_effect = size
    cm.CM_Get_Device_ID_ListW.side_effect = fill
    service = Mock(return_value='winusb')
    monkeypatch.setattr(usb, '_service', service)
    assert usb.screen_driver_mismatch() is None
    service.assert_not_called()
    ids.append(target.lower() + r'\SCREEN')
    assert usb.screen_driver_mismatch() == 'WinUSB'
    service.assert_called_once_with(ids[-1])
    for driver in ('HidUsb', 'usbccgp'):
        service.return_value = driver
        assert usb.screen_driver_mismatch() is None
    service.side_effect = PermissionError()
    assert usb.screen_driver_mismatch() is None


def test_windows_misbound_screen_blocks_flash_before_hid_or_dfu(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, 'platform', 'win32')
    monkeypatch.setattr(dfu_ops, 'FlashMutex', Mock())
    monkeypatch.setattr(patch_screen, 'screen_driver_mismatch', lambda: 'WinUSB')
    monkeypatch.setattr(patch_screen, '_aula_hub_running', lambda: False)
    monkeypatch.setattr(patch_screen, 'pause_service', lambda: (None, None, None))
    monkeypatch.setattr(patch_screen, 'probe_hid_screen', lambda: pytest.fail('unexpected HID'))
    monkeypatch.setattr(sys, 'stdin', io.StringIO())
    patch_screen.main(['--gui-json', '--restore', '--backup', str(tmp_path)])
    last = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert last['type'] == 'error' and '5542:0001' in last['message'] and 'WinUSB' in last['message']


@pytest.mark.parametrize('problem', [None, 0, 43])
def test_libusb_not_supported_alone_never_prompts_for_driver(monkeypatch, problem):
    monkeypatch.setattr(sys, 'platform', 'win32')
    monkeypatch.setattr(patch_screen, 'find_dfu_device', lambda: (USB(1), device()))
    monkeypatch.setattr(flash, 'Session', Mock(side_effect=NotImplementedError()))
    monkeypatch.setattr(dfu_ops, 'windows_dfu_problem', lambda: problem)

    with pytest.raises(patch_screen.DfuConnectionTimeout, match='请勿替换'):
        patch_screen.open_dfu_with_driver_help(wait_s=0)


def test_windows_driverless_dfu_resume_and_cancel(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(patch_screen, 'unique_screen_path', lambda: None)
    monkeypatch.setattr(sys, 'platform', 'win32')
    monkeypatch.setattr(dfu_ops, 'FlashMutex', Mock())
    monkeypatch.setattr(dfu_ops, 'windows_dfu_problem', lambda: 28)
    monkeypatch.setattr(patch_screen, '_aula_hub_running', lambda: False)
    monkeypatch.setattr(patch_screen, 'pause_service', lambda: (None, None, None))
    monkeypatch.setattr(patch_screen, 'find_dfu_device', lambda: (None, None))
    monkeypatch.setattr(patch_screen, 'probe_hid_screen', lambda: pytest.fail('already in DFU'))
    monkeypatch.setattr(flash, 'Session', lambda *a, **kw: pytest.fail('no libusb device'))
    patch_screen.run_probe_json(tmp_path)
    info = json.loads(capsys.readouterr().out)
    assert info['dfu_present'] and info['dfu_problem'] == 28

    monkeypatch.setattr(sys, 'stdin', io.StringIO())
    install = Mock(side_effect=patch_screen.screen_driver.AuthorizationCancelled())
    monkeypatch.setattr(patch_screen.screen_driver, 'bind', install)
    assert patch_screen.main(['--gui-json', '--restore', '--backup', str(tmp_path)]) == 0
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    install.assert_called_once_with('dfu')
    assert not any(e['type'] == 'prompt' for e in events)
    assert events[-1]['mode'] == 'cancelled'


def test_windows_driver_install_waits_for_real_validated_dfu(monkeypatch):
    usb, dev = USB(1), device()
    gui = Mock()
    install = Mock()
    monkeypatch.setattr(patch_screen.screen_driver, 'bind', install)
    monkeypatch.setattr(patch_screen, '_GUI', gui)
    monkeypatch.setattr(sys, 'platform', 'win32')
    monkeypatch.setattr(patch_screen, 'time', SimpleNamespace(monotonic=lambda: 0, sleep=lambda s: None))
    monkeypatch.setattr(patch_screen, 'find_dfu_device', Mock(side_effect=[(None, None)] * 4 + [(usb, dev)]))
    monkeypatch.setattr(dfu_ops, 'windows_dfu_problem', Mock(side_effect=[28, 28, None, 0]))
    backend, actual, session = patch_screen.open_dfu_with_driver_help()
    install.assert_called_once_with('dfu')
    gui.prompt.assert_not_called()
    assert backend is usb and actual is dev and session.gate.descriptors_ok
    session.close()
    assert usb.calls[-1] == 'close' and 'erase' not in usb.calls


def test_dfu_timeout_after_hid_entry_has_specific_gui_error(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, 'platform', 'win32')
    monkeypatch.setattr(sys, 'stdin', io.StringIO())
    monkeypatch.setattr(dfu_ops, 'FlashMutex', Mock())
    monkeypatch.setattr(patch_screen, '_aula_hub_running', lambda: False)
    client = Mock()
    monkeypatch.setattr(patch_screen, 'pause_service', lambda: (client, 'running', 'old'))
    monkeypatch.setattr(patch_screen, 'find_dfu_device', lambda: (None, None))
    monkeypatch.setattr(patch_screen, 'probe_hid_screen', lambda: dict(
        model='screen', build='stock', realtime=False, path='verified'))
    enter = Mock()
    monkeypatch.setattr(patch_screen, 'enter_dfu_via_hid', enter)
    now = [0.]
    monkeypatch.setattr(patch_screen, 'time', SimpleNamespace(
        monotonic=lambda: now[0], sleep=lambda seconds: now.__setitem__(0, now[0] + seconds)))
    monkeypatch.setattr(dfu_ops, 'windows_dfu_problem', lambda: 43 if 2 < now[0] < 4 else None)
    monkeypatch.setattr(flash, 'Session', lambda *a, **kw: pytest.fail('no libusb device'))
    assert patch_screen.main(['--gui-json', '--restore', '--backup', str(tmp_path)]) == 1
    enter.assert_called_once_with(expected_path='verified')
    client.post.assert_not_called()
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [e['step'] for e in events if e['type'] == 'step'] == [1, 2, 3]
    assert not any(e['type'] == 'prompt' for e in events)
    assert sum('代码 43' in e.get('text', '') for e in events) == 1
    assert events[-1]['code'] == 'DFU_TIMEOUT' and events[-1]['backup_dir'] is None
    assert now[0] >= patch_screen.DFU_WAIT_S


@pytest.mark.parametrize(('platform', 'problem', 'message'), [
    ('win32', None, '超时'), ('win32', 0, 'Windows 已识别'), ('win32', 43, '代码 43'),
    ('win32', OSError('PnP unavailable'), '超时'), ('darwin', None, '超时'),
])
def test_dfu_timeout_never_guesses_driver_or_cable(monkeypatch, platform, problem, message):
    monkeypatch.setattr(sys, 'platform', platform)
    gui = Mock()
    gui.prompt.side_effect = AssertionError('unexpected driver prompt')
    monkeypatch.setattr(patch_screen, '_GUI', gui)
    monkeypatch.setattr(patch_screen, 'find_dfu_device', lambda: (None, None))
    pnp = Mock(side_effect=problem) if isinstance(problem, OSError) else Mock(return_value=problem)
    monkeypatch.setattr(dfu_ops, 'windows_dfu_problem', pnp)
    with pytest.raises(RuntimeError, match=message) as err:
        patch_screen.open_dfu_with_driver_help(wait_s=0)
    assert '未写入固件' in str(err.value) and '请确认键盘通过有线' not in str(err.value)
    assert pnp.call_count == int(platform == 'win32')


def test_safe_probe_missing_libusb(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, 'platform', 'darwin')
    monkeypatch.setattr(patch_screen, 'find_dfu_device', Mock(side_effect=ImportError('missing pyusb')))
    monkeypatch.setattr(patch_screen, '_aula_hub_running', lambda: False)
    patch_screen.run_probe_json(tmp_path)
    info = json.loads(capsys.readouterr().out)
    assert info['supported'] and info['supports_backup_free_restore']
    assert info['driver_mode'] == 'native' and 'zadig_bundled' not in info
    assert info['dfu_error'] == 'missing pyusb'
    assert dfu_ops.restore_command(tmp_path).startswith('python3 -B tools/patch_screen.py --restore')


@pytest.mark.parametrize(('platform', 'extension'), [('win32', '.exe'), ('darwin', '')])
def test_toolchain_resolution(tmp_path, monkeypatch, platform, extension):
    monkeypatch.setattr(sys, 'platform', platform)
    directory = tmp_path / 'toolchain'
    bindir = directory / 'bin'
    bindir.mkdir(parents=True)
    for tool in ('gcc', 'nm', 'objcopy'):
        (bindir / f'arm-none-eabi-{tool}{extension}').touch(mode=0o755)
    monkeypatch.setenv('NEOS75_TOOLCHAIN', str(directory))
    gcc = bindir / ('arm-none-eabi-gcc' + extension)
    assert make_patch.compiler() == gcc
    assert patch_screen._toolchain_ready(directory)
    if platform == 'darwin':
        monkeypatch.delenv('NEOS75_TOOLCHAIN')
        monkeypatch.setattr(make_patch, 'ROOT', tmp_path / 'missing')
        monkeypatch.setenv('PATH', str(bindir))
        if os.name == 'nt':
            monkeypatch.setattr(make_patch.shutil, 'which', lambda name: str(bindir / name))
        assert make_patch.compiler() == gcc


def synthetic_prebuilt(directory):
    for version in make_patch.RELEASE_VERSIONS:
        synthetic_release(directory / make_patch.prebuilt_subdir(version), version)


def synthetic_release(directory, version):
    for stock_target in make_patch.release_targets(version):
        target = make_patch.release_target(stock_target, version)
        size = target.known_patch_images[0][0] - (target.code_addr - make_patch.BASE)
        code = (bytes.fromhex('00bf') * ((size + 1) // 2))[:size]
        names = ['rt_init', 'rt_ep0_setup', 'rt_ep0_out', *(h[3] for h in target.hooks),
                 *(c[3] for c in target.calls)]
        symbols = {name: target.code_addr + 2 * i for i, name in enumerate(names)}
        manifest = dict(format=1, variant='release', target=target.name, build_string=target.build_string,
                        proto_version=2, patch_version=version,
                        input_sha256=target.sha256, approved_release_sha256=target.approved_release_sha256,
                        code_addr=hex(target.code_addr), code_bytes=len(code), code_sha256=make_patch.digest(code),
                        symbols={name: hex(addr) for name, addr in symbols.items()},
                        patches=make_patch._compute_patch_entries(target, symbols, ep0=version == make_patch.PATCH_VERSION))
        folder = directory / target.name
        folder.mkdir(parents=True)
        (folder / 'manifest.json').write_text(json.dumps(manifest))
        (folder / 'rt_release_code.bin').write_bytes(code)


@pytest.mark.parametrize('fault', ['missing', 'partial', 'corrupt', None])
def test_prebuilt_cli_strict_all_targets(tmp_path, monkeypatch, fault):
    src = tmp_path / 'input'
    res = tmp_path / 'stage'
    monkeypatch.setattr(build_app, 'RES', res)
    monkeypatch.setattr(build_app, 'VENV_PY', Path(sys.executable))
    monkeypatch.setattr(sys, 'platform', 'darwin')
    monkeypatch.setattr(build_app, 'MAC', True)
    for name in ('mac_runtime', 'design', 'build_info', 'icon', 'smoke'):
        monkeypatch.setattr(build_app, name, Mock())
    helper = res / 'helpers/Neos75Helper'
    media = res / 'helpers/media-remote'

    def fake_helper(cmd):
        if cmd[1] == ROOT / 'tools/build_media_remote.py':
            assert cmd == [sys.executable, ROOT / 'tools/build_media_remote.py', '--output', media]
            media.mkdir(parents=True)
            (media / 'mediaremote-adapter.pl').touch()
            return
        assert cmd == [sys.executable, ROOT / 'tools/build_mac_helper.py', '--arch', build_app.host_arch(), '--packaged', '--output', helper]
        helper.parent.mkdir(parents=True)
        helper.touch(mode=0o755)

    monkeypatch.setattr(build_app, 'run', fake_helper)
    monkeypatch.setattr(make_patch, 'compiler', Mock(side_effect=AssertionError('unexpected compile')))
    monkeypatch.setattr(sys, 'argv', ['build_app.py', '--stage-only', '--prebuilt-dir', str(src)])
    monkeypatch.setenv('NEOS75_PREBUILT', str(tmp_path / 'ignored-env'))
    if fault != 'missing':
        synthetic_prebuilt(src)
    if fault == 'partial':
        (src / make_patch.TARGETS[-1].name / 'manifest.json').unlink()
    if fault == 'corrupt':
        (src / make_patch.TARGETS[-1].name / 'rt_release_code.bin').write_bytes(b'x')
    if fault:
        with pytest.raises(ValueError):
            build_app.main()
        assert not res.exists()
        return
    build_app.main()
    assert helper.is_file()
    assert make_patch.prebuilt_ready(res / 'flasher/prebuilt')
    assert all(make_patch.prebuilt_ready(res / 'flasher/prebuilt', version=v) for v in make_patch.RELEASE_VERSIONS)
    assert (res / 'flasher/firmware/dual_hid.h').is_file()
    assert (res / 'flasher/firmware/hid_feature.h').is_file()
    assert (res / 'flasher/tools/dfu_ops.py').is_file()
    assert not list(res.rglob('*zadig*'))


@pytest.mark.parametrize('swap', [False, True])
def test_macos_restore_without_backup_through_confirmation(tmp_path, monkeypatch, swap):
    from dataclasses import replace
    monkeypatch.setattr(patch_screen, 'unique_screen_path', lambda: None)

    usb = USB(0)
    dev = device()
    boot = bytearray(flash.BASE)
    struct.pack_into('<II', boot, 0, 0x20001000, 0x101)
    boot[0x7f00:0x7f10] = flash.TRIAL_ROW_ACTIVE
    stock = bytearray(b'\xff' * make_patch.APP_SIZE)
    struct.pack_into('<II', stock, 0, 0x20002000, flash.BASE + 1)
    base = make_patch.TARGETS[0]
    for _, addr, old in make_patch._expected_patch_slots(base):
        offset = addr - flash.BASE
        stock[offset:offset + 4] = bytes.fromhex(old)
    target = replace(base, sha256=make_patch.digest(stock),
                     known_bootloader_stable_shas=(patch_screen.bootloader_stable_sha256(boot),))
    monkeypatch.setattr(make_patch, 'SHA256', target.sha256)
    monkeypatch.setattr(make_patch, 'TARGETS', (target,))
    usb.memory[:flash.BASE] = boot
    usb.memory[flash.BASE:flash.LIMIT] = stock
    usb.memory[target.init_table[0]] ^= 1
    usb.memory[make_patch.CODE:make_patch.CODE + 4] = b'TEST'
    config = b'C' * flash.SECTOR
    usb.memory[flash.LIMIT:] = config
    backup = tmp_path / 'backup'
    assert not backup.exists()
    if os.name == 'nt':
        monkeypatch.setattr(dfu_ops, 'FlashMutex', Mock(return_value=Mock()))
    monkeypatch.setattr(sys, 'platform', 'darwin')
    monkeypatch.setattr(patch_screen, 'DEFAULT_BACKUP_DIR', backup)
    monkeypatch.setattr(patch_screen, '_aula_hub_running', lambda: False)
    monkeypatch.setattr(patch_screen, 'pause_service', lambda: (None, None, None))
    monkeypatch.setattr(patch_screen, 'find_dfu_device', lambda: (usb, dev))
    now = [0.]
    monkeypatch.setattr(patch_screen, 'time', SimpleNamespace(
        monotonic=lambda: now[0], sleep=lambda seconds: now.__setitem__(0, now[0] + seconds)))
    def confirm(prompt, assume_yes, details):
        assert details['restore_source'] == 'flash_unpatch'
        assert (backup / 'app_8000_7F000.bin').read_bytes() == stock
        if swap:
            replacement = device(address=dev.address + 1)
            monkeypatch.setattr(patch_screen, 'find_dfu_device', lambda: (usb, replacement))
        return True
    def probe():
        assert now[0] >= 20 and usb.calls.count('manifest') == 1
        monkeypatch.setattr(patch_screen, 'find_dfu_device', lambda: (usb, None))
        return dict(model='fake', build='unit test', realtime=False)

    monkeypatch.setattr(patch_screen, 'confirm_before_write', confirm)
    monkeypatch.setattr(patch_screen, 'probe_hid_screen', probe)
    if swap:
        with pytest.raises(RuntimeError, match='地址已变化'):
            patch_screen.main(['--restore'])
        assert 'erase' not in usb.calls
    else:
        assert patch_screen.main(['--restore']) == 0
        assert usb.memory[flash.BASE:flash.LIMIT] == stock
    assert usb.calls.count('set') == 1
    assert usb.memory[:flash.BASE] == boot and usb.memory[flash.LIMIT:] == config


def test_entry_import_without_windows_modules():
    # Importing the CLI and parsing its help must not enumerate a device.
    code = """import sys
sys.platform = 'darwin'
sys.modules['winreg'] = None
sys.modules['hid'] = None
from tools import enter_dfu
enter_dfu.main(['--help'])
"""
    subprocess.run([sys.executable, '-c', code], cwd=ROOT, check=True, capture_output=True)


@pytest.mark.parametrize(('output', 'running'), [('/Applications/Aula Hub.app/Contents/MacOS/Aula Hub', True),
                                                 ('/bin/sh\n/usr/local/bin/aulahub-helper', False),
                                                 (OSError('ps denied'), False)])
def test_aula_hub_detection(monkeypatch, output, running):
    monkeypatch.setattr(sys, 'platform', 'darwin')
    proc = Mock(side_effect=output) if isinstance(output, Exception) else Mock(return_value=output)
    monkeypatch.setattr(subprocess, 'check_output', proc)
    assert dfu_ops.aula_hub_running() is running


def test_flasher_smoke_on_staged_mac_scripts(tmp_path, monkeypatch):
    if sys.platform != 'darwin':
        pytest.skip('runs with the macOS interpreter')
    src = tmp_path / 'input'
    resources = tmp_path / 'resources'
    synthetic_prebuilt(src)
    monkeypatch.setattr(build_app, 'RES', resources)
    monkeypatch.setenv('NEOS75_BACKUP', str(tmp_path / 'no-stock-backup'))
    build_app.flasher_bundle(build_app.load_prebuilt_bundle(src))
    env = build_app._clean_smoke_env(resources, tmp_path / 'sandbox')
    build_app._smoke_flasher_clean_env(Path(sys.executable), resources, env, tmp_path / 'sandbox')


def test_flash_import_and_silence_without_sdk(tmp_path):
    code = """import sys
sys.modules['PIL'] = None
import flash
assert 'dfu_ops' in sys.modules and 'neos75screen' not in sys.modules
import dfu_ops
dfu_ops.record_reboot_silence(20)
assert 0 < dfu_ops.remaining_reboot_silence() <= 20
"""
    subprocess.run([sys.executable, '-S', '-c', code], cwd=ROOT / 'tools', check=True)
    assert (tmp_path / 'reboot_silence.json').exists()


@pytest.mark.skipif(os.name == 'nt', reason='POSIX flock')
def test_mutex_excludes_other_home(tmp_path, monkeypatch):
    other = tmp_path / 'other'
    with dfu_ops.FlashMutex():
        assert (dfu_ops.default_data_dir() / 'flashing.lock').is_file()
        monkeypatch.setenv('NEOS75_HOME', str(other))
        with pytest.raises(BlockingIOError):
            dfu_ops.FlashMutex().acquire()
        assert not (other / 'flashing.lock').exists()
    assert not (dfu_ops.default_data_dir() / 'flashing.lock').exists()
    with dfu_ops.FlashMutex():
        assert (other / 'flashing.lock').is_file()


@pytest.mark.parametrize('mode,runner,state,version,fault,allowed', [
    ('--version', 'running', 'connected', True, None, 'version'),
    ('--version', 'stopped', 'idle', False, None, 'refuse'),
    ('--enter', 'running', 'idle', False, None, 'refuse'),
    ('--enter', 'stopped', 'connected', False, None, 'refuse'),
    ('--enter', 'stopped', 'absent', False, None, 'enter'),
    ('--enter', 'stopped', 'idle', False, None, 'enter'),
    ('--enter', 'stopped', 'idle', True, 'pid', 'refuse'),
    ('--version', 'stopped', 'idle', True, 'timeout', 'refuse'),
    ('--enter', 'stopped', 'idle', False, 'http', 'refuse'),
])
def test_standalone_verifies_service(tmp_path, monkeypatch, capsys, mode, runner, state, version, fault, allowed):
    pid = os.getpid()
    # A service using its default home still owns the one physical device.
    directory = dfu_ops.default_data_dir()
    directory.mkdir(parents=True)
    (directory / 'service.json').write_text(json.dumps(dict(pid=pid, port=12345, token='test')))
    calls = []
    dev = dict(state=state, **(dict(model='model', build='build') if version else {}))

    class Peer:
        def __init__(self, host, port, timeout):
            assert host == '127.0.0.1' and port == 12345 and timeout <= 2

        def request(self, method, path, headers):
            calls.append(path)
            assert method == 'GET'

            if path == '/api/health':
                self.reply = dict(ok=True, pid=pid + (fault == 'pid'))
            else:
                assert headers == {'X-Neos75-Token': 'test'}
                self.reply = dict(service=dict(pid=pid), runner=dict(state=runner), device=dev)
                if fault == 'timeout':
                    raise TimeoutError()

        def getresponse(self):
            return SimpleNamespace(status=503 if fault == 'http' else 200, read=lambda: json.dumps(self.reply))

        def close(self):
            pass

    monkeypatch.setattr(dfu_ops.http.client, 'HTTPConnection', Peer)
    probe, enter = Mock(return_value=b'fake'), Mock()
    monkeypatch.setattr(enter_dfu, 'unique_screen_path', probe)
    monkeypatch.setattr(enter_dfu, 'enter_dfu_via_hid', enter)
    if allowed == 'refuse':
        with pytest.raises(RuntimeError, match='neos75ctl (stop|shutdown)'):
            enter_dfu.main([mode])
    else:
        enter_dfu.main([mode])
    if allowed == 'enter':
        enter.assert_called_once_with(b'fake')
    else:
        probe.assert_not_called()
        enter.assert_not_called()
    if allowed == 'version':
        assert capsys.readouterr().out.splitlines() == ['model', 'build']
    assert calls[0] == '/api/health'
    if fault not in ('pid', 'http'):
        assert calls == ['/api/health', '/api/status']


@pytest.mark.parametrize('damage', ['short', 'noop', 'changed-symbol', 'missing-symbol', 'odd', 'out-of-range',
                                    'previous-version', 'missing-ep0', 'wrong-ep0'])
def test_build_rejects_invalid_prebuilt(tmp_path, damage):
    synthetic_prebuilt(tmp_path)
    folder = tmp_path / make_patch.TARGETS[0].name
    path = folder / 'manifest.json'
    manifest = json.loads(path.read_text())
    if damage == 'short':
        code = b'unit test runtime'
        (folder / 'rt_release_code.bin').write_bytes(code)
        manifest.update(code_bytes=len(code), code_sha256=make_patch.digest(code))
    elif damage == 'noop':
        manifest['patches'][0]['new'] = manifest['patches'][0]['original']
    elif damage == 'missing-symbol':
        del manifest['symbols']['rt_init']
    elif damage == 'previous-version':
        manifest['patch_version'] = 5
    elif damage == 'missing-ep0':
        del manifest['symbols']['rt_ep0_out']
    elif damage == 'wrong-ep0':
        slot = next(h for h in manifest['patches'] if h['name'] == 'ep0_setup')
        slot['new'] = slot['original']
    else:
        offset = {'changed-symbol': 4, 'odd': 1, 'out-of-range': manifest['code_bytes']}[damage]
        manifest['symbols']['rt_init'] = hex(make_patch.TARGETS[0].code_addr + offset)
    path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError):
        build_app.load_prebuilt_bundle(tmp_path)


@pytest.mark.parametrize('override', ['--force', '--yes', '--allow-unknown-bootloader', '--restore-source=baseline', '--backup=tmp'])
def test_rescue_refuses_overrides(override):
    with pytest.raises(SystemExit) as exc:
        patch_screen.main(['--restore', '--rescue', override])
    assert exc.value.code == 2


@pytest.mark.parametrize('mismatch', [None, 'WinUSB'])
def test_rescue_restores_hid_without_entering_dfu(mismatch, monkeypatch, capsys):
    monkeypatch.setattr(sys, 'stdin', io.StringIO())
    monkeypatch.setattr(dfu_ops, 'FlashMutex', Mock())
    monkeypatch.setattr(patch_screen, 'pause_service', lambda: (None, None, None))
    monkeypatch.setattr(patch_screen, 'ensure_aula_hub_closed', lambda: None)
    monkeypatch.setattr(patch_screen, 'probe_dfu', lambda: (None, None, None))
    monkeypatch.setattr(patch_screen, 'screen_driver_mismatch', lambda: mismatch)
    install = Mock()
    monkeypatch.setattr(patch_screen.screen_driver, 'bind', install)
    monkeypatch.setattr(patch_screen, 'unique_screen_path', lambda: 'screen')
    wait = Mock(return_value='screen')
    monkeypatch.setattr(patch_screen, 'wait_for_normal_hid', wait)
    monkeypatch.setattr(patch_screen, 'probe_hid_screen', lambda: dict(
        _release_info(), path='screen', model=patch_screen.SCREEN_MODEL, realtime=False))
    for name in ('enter_dfu_via_hid', 'open_dfu_with_driver_help', 'write_image_with_recovery'):
        monkeypatch.setattr(patch_screen, name, Mock(side_effect=AssertionError(name)))
    assert patch_screen.main(['--gui-json', '--restore', '--rescue']) == 0
    result = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert result['mode'] == 'connected'
    wait.assert_called_once_with(cancellable=True, rescue_dfu=False)
    if mismatch:
        install.assert_called_once_with('hid')
    else:
        install.assert_not_called()


def test_only_continuous_expected_dfu_can_reach_restore(monkeypatch):
    monkeypatch.setattr(patch_screen, 'probe_dfu', lambda: (None, device(), None))
    monkeypatch.setattr(patch_screen, 'unique_screen_path', lambda: None)
    monkeypatch.setattr(patch_screen, 'RECONNECT_WAIT_S', 0)
    with pytest.raises(RuntimeError, match='接口状态'):
        patch_screen.rescue_connection(False)
    assert patch_screen.rescue_connection(True) is None
    times = iter([0, 0, 2])
    responses = iter([device(), None, device()])
    monkeypatch.setattr(patch_screen, 'RECONNECT_WAIT_S', 1)
    monkeypatch.setattr(patch_screen, 'probe_dfu', lambda: (None, next(responses), None))
    monkeypatch.setattr(patch_screen, 'time', SimpleNamespace(monotonic=lambda: next(times), sleep=lambda _: None))
    with pytest.raises(patch_screen.DisplayUnverified):
        patch_screen.rescue_connection(True)
