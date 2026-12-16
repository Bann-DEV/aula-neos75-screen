import builtins
import hashlib
from pathlib import Path
import struct
import subprocess
import sys
import pytest
import flash


def image(n=0x1001):
    return struct.pack('<II',0x2000c548,0x81bd)+b'\xff'*(n-8)


def ready(plan=None):
    g=flash.Gate(plan); g.descriptors_ok=True; return g


@pytest.mark.parametrize('address',[0,0x7000,0x7f00,0x7fff,0x8001,0xa000,0x7f000,0x80000,0x70000000,0xffffffff])
def test_erase_white_list_rejects(address):
    gate=ready(flash.Plan(image()))
    with pytest.raises(ValueError): gate.authorize(False,1,0,b'\x41'+struct.pack('<I',address))


@pytest.mark.parametrize('n',[0,7,0x77001,0x78000])
def test_image_length_rejects(n):
    with pytest.raises(ValueError): flash.Plan(b'\0'*n)


@pytest.mark.parametrize('sp',[0,0x1fffffff,0x21000000,0x70000000,0xffffffff])
def test_stack_rejects(sp):
    data=bytearray(image()); struct.pack_into('<I',data,0,sp)
    with pytest.raises(ValueError): flash.Plan(data)


def test_sector_padding_max_image_and_read_only():
    plan=flash.Plan(image()); assert plan.sectors==(0x8000,0x9000)
    assert plan.sector(0x9000)==b'\xff'*4096
    assert flash.Plan(image(0x77000)).sectors[-1]==0x7e000
    with pytest.raises(ValueError): ready().authorize(False,1,0,b'\x41\0\x80\0\0')
    for addr in (0x80000,0x70000000):
        with pytest.raises(ValueError): ready().authorize(False,1,0,b'\x21'+struct.pack('<I',addr))


def test_exact_data_sequence_and_exit_requires_matching_readback():
    plan=flash.Plan(image()); g=ready(plan)
    erase=b'\x41'+struct.pack('<I',0x8000); set_address=b'\x21'+struct.pack('<I',0x8000)
    g.authorize(False,1,0,erase); g.completed(False,1,0,erase)
    g.authorize(False,1,0,set_address); g.completed(False,1,0,set_address)
    bad=bytearray(plan.sector(0x8000)); bad[50]^=1
    with pytest.raises(ValueError): g.authorize(False,1,2,bytes(bad))
    g.authorize(False,1,2,plan.sector(0x8000)); g.completed(False,1,2,plan.sector(0x8000))
    with pytest.raises(ValueError): g.authorize(False,1,2,plan.sector(0x8000))
    with pytest.raises(ValueError): g.authorize(False,1,0,b'')
    with pytest.raises(ValueError): g.verify(plan.image)
    assert not g.verified
    g.verify(plan.padded); g.authorize(False,1,0,b'')
    bad=bytearray(plan.padded); bad[-1]^=1
    with pytest.raises(ValueError): g.verify(bad)
    with pytest.raises(ValueError): g.authorize(False,1,0,b'')


def test_unvalidated_and_unknown_requests_rejected():
    g=flash.Gate(flash.Plan(image()))
    for req,value,payload in ((1,0,b'\x41\0\x80\0\0'),(0,0,b''),(4,0,b''),
                              (1,0,b'\x41'),(1,3,b'\xff'*4096)):
        with pytest.raises(ValueError): g.authorize(False,req,value,payload)
    g=ready(); g.address=0x7f000; g.upload_next=2
    with pytest.raises(ValueError): g.authorize(True,2,2,4097)
    with pytest.raises(ValueError): g.authorize(True,2,3,4096)
    with pytest.raises(ValueError): g.authorize(True,1,0,6)


def test_dry_run_never_imports_usb(monkeypatch,capsys):
    original_import=builtins.__import__
    def checked_import(name,*args,**kwargs):
        assert not name.startswith(('usb','libusb','enter_dfu'))
        return original_import(name,*args,**kwargs)
    monkeypatch.setattr(builtins,'__import__',checked_import)
    path=Path(__file__).resolve().parents[1]/'build/neos75_rt_dev.bin'
    assert flash.main(['--image',str(path),'--dry-run'])==0
    assert '0x08000' in capsys.readouterr().out
    assert flash.main(['--restore','--dry-run'])==0
    assert flash.main(['--dump','unused','--dry-run'])==0


def test_checks_remain_effective_under_optimized_python():
    source='import flash; flash.Plan(bytes(0x78000))'
    result=subprocess.run([sys.executable,'-B','-O','-c',source],cwd=Path(flash.__file__).parent,
                          capture_output=True,text=True)
    assert result.returncode!=0 and 'ValueError' in result.stderr


def test_session_blocks_backend_before_any_bad_write():
    class Backend:
        def ctrl_transfer(self,*args): raise AssertionError('Backend must not be called')
    session=flash.Session.__new__(flash.Session)
    session.device=type('Device',(),{'idVendor':0x5542,'idProduct':0x1000})()
    session.backend=Backend(); session.gate=ready(flash.Plan(image())); session.handle=None
    with pytest.raises(ValueError): session.ctrl(False,1,0,b'\x41\0\xf0\x07\0')


@pytest.mark.parametrize('corrupt,flag_set',[(False,True),(True,True),(False,False)])
def test_complete_dfu_sequence_with_fake_memory(corrupt,flag_set,monkeypatch,tmp_path):
    monkeypatch.setenv("NEOS75_HOME", str(tmp_path))
    # The reboot marker is mirrored to the default profile even with NEOS75_HOME set.
    monkeypatch.setattr(flash.dfu_ops, 'default_data_dir', lambda: tmp_path / 'profile')
    class Backend:
        def __init__(self):
            self.memory=bytearray(b'\x55'*0x80000)
            self.state=2; self.address=0; self.requests=[]
        def ctrl_transfer(self,handle,kind,request,value,index,buf,timeout):
            self.requests.append((kind,request,value,bytes(buf)))
            if kind==0xa1 and request==3:
                buf[:]=__import__('array').array('B',[0,0,0,0,self.state,0])
            elif kind==0xa1 and request==2:
                addr=self.address+(value-2)*4096
                data=bytearray(self.memory[addr:addr+len(buf)])
                if corrupt: data[0]^=1
                buf[:]=__import__('array').array('B',data); self.state=9
            elif request==6: self.state=2
            elif request==1:
                if not buf: self.state=8
                elif value==0 and buf[0]==0x41:
                    addr=struct.unpack_from('<I',buf,1)[0]
                    self.memory[addr:addr+4096]=b'\xff'*4096; self.state=5
                    if flag_set: self.memory[0x7f00:0x7f04]=struct.pack('<I',0x55aaaa55)
                elif value==0 and buf[0]==0x21:
                    self.address=struct.unpack_from('<I',buf,1)[0]; self.state=5
                elif value==2:
                    self.memory[self.address:self.address+4096]=bytes(buf); self.state=5
                else: raise AssertionError('Unexpected DFU request')
            else: raise AssertionError('Unexpected USB request')
            return len(buf)
    plan=flash.Plan(image()); s=flash.Session.__new__(flash.Session)
    s.device=type('Device',(),{'idVendor':0x5542,'idProduct':0x1000})()
    s.backend=Backend(); s.gate=ready(plan); s.handle=None
    if corrupt or not flag_set:
        with pytest.raises(ValueError,match='Readback mismatch' if corrupt else 'Trial flag mismatch'): s.write()
    else:
        s.write()
        assert bytes(s.backend.memory[0x8000:0xa000])==plan.padded
    exits=[r for r in s.backend.requests if r[:3]==(0x21,1,0) and not r[3]]
    assert bool(exits)==(not corrupt and flag_set)
    expected_boot=bytearray(b'\x55'*0x8000)
    if flag_set: expected_boot[0x7f00:0x7f04]=struct.pack('<I',0x55aaaa55)
    assert s.backend.memory[:0x8000]==expected_boot
    assert s.backend.memory[0xa000:]==b'\x55'*(0x80000-0xa000)


def _dfu_suffix(payload: bytes, vid: int = 0x5542, pid: int = 0x1000, *, corrupt_crc: bool = False) -> bytes:
    import zlib
    head = struct.pack('<HHHH3sB', 0xFFFF, pid, vid, 0x0100, b'UFD', 16)
    crc = (zlib.crc32(payload + head) ^ 0xFFFFFFFF) & 0xFFFFFFFF
    if corrupt_crc:
        crc ^= 1
    return head + struct.pack('<I', crc)


def _fake_ui_pack(banner: str = 'LVGL ALL BIN VER NEOS 480*360       V1.0.1 2026-11-11 22:29:50',
                  body_size: int = 0x1020, *, with_suffix: bool = True,
                  corrupt_crc: bool = False, vid: int = 0x5542, pid: int = 0x1000) -> bytes:
    hdr = bytearray(0x174)
    b = banner.encode('ascii')
    hdr[:len(b)] = b
    struct.pack_into('<I', hdr, 0x40, 1)
    struct.pack_into('<III', hdr, 0x44, 0, 0x174, body_size)
    name = b'/mergeFontHeaderBinFile.bin'
    hdr[0x50:0x50 + len(name)] = name
    payload = bytes(hdr) + (b'\xAB' * body_size)
    if not with_suffix:
        return payload
    return payload + _dfu_suffix(payload, vid=vid, pid=pid, corrupt_crc=corrupt_crc)


def test_external_ui_plan_validation_and_dfu_suffix():
    raw = _fake_ui_pack(body_size=0x1200, with_suffix=True)
    plan = flash.ExternalUiPlan(raw)
    assert plan.base == flash.EXT_UI_BASE == 0x70080000
    assert plan.sectors == (0x70080000, 0x70081000)
    assert plan.image == raw[:-16]
    assert '2026-11-11' in plan.banner

    # Plain stripped payload without suffix also accepted
    stripped_plan = flash.ExternalUiPlan(raw[:-16])
    assert stripped_plan.sha256 == plan.sha256

    # Reject corrupt DFU CRC, wrong VID:PID, or non-UI payload
    with pytest.raises(ValueError, match='CRC-32'):
        flash.ExternalUiPlan(_fake_ui_pack(corrupt_crc=True))
    with pytest.raises(ValueError, match='target mismatch'):
        flash.ExternalUiPlan(_fake_ui_pack(vid=0x2E3C, pid=0xDF11))
    with pytest.raises(ValueError, match='UI pack header'):
        flash.ExternalUiPlan(b'\x00' * 0x200)


def test_gate_external_ui_isolation_and_multi_region_verify():
    app_plan = flash.Plan(image())
    ui_plan = flash.ExternalUiPlan(_fake_ui_pack(body_size=0x200))

    # Default Gate(app_plan) MUST still reject all external flash addresses
    default_gate = ready(app_plan)
    for addr in (0x70000000, 0x7007F000, 0x70080000):
        with pytest.raises(ValueError):
            default_gate.authorize(False, 1, 0, b'\x21' + struct.pack('<I', addr))
        with pytest.raises(ValueError):
            default_gate.authorize(False, 1, 0, b'\x41' + struct.pack('<I', addr))

    # Multi-region Gate allows exact UI + App sectors, STILL blocks Page 5 (0x70000000..0x7007FFFF) and bootloader/config
    g = flash.Gate(app_plan, extra_plans=(ui_plan,))
    g.descriptors_ok = True
    for forbidden in (0x0000, 0x7000, 0x7F000, 0x80000, 0x70000000, 0x70001000, 0x7007F000, 0x70081000, 0x71000000):
        with pytest.raises(ValueError):
            g.authorize(False, 1, 0, b'\x41' + struct.pack('<I', forbidden))
    # Page 5 custom image region is also unreadable
    with pytest.raises(ValueError):
        g.authorize(False, 1, 0, b'\x21' + struct.pack('<I', 0x70001000))

    # Manifest requires BOTH plans to be verified
    g.verify(ui_plan.padded, ui_plan)
    assert not g.verified
    with pytest.raises(ValueError, match='Exit requires exact image readback'):
        g.authorize(False, 1, 0, b'')
    g.verify(app_plan.padded, app_plan)
    assert g.verified
    g.authorize(False, 1, 0, b'')


@pytest.mark.parametrize('corrupt_ui', [False, True])
def test_multi_region_session_write_and_header_read(corrupt_ui, monkeypatch, tmp_path):
    monkeypatch.setenv("NEOS75_HOME", str(tmp_path))
    monkeypatch.setattr(flash.dfu_ops, 'record_reboot_silence', lambda _s: None)
    app_plan = flash.Plan(image())
    ui_raw = _fake_ui_pack(body_size=0x200)
    ui_plan = flash.ExternalUiPlan(ui_raw)

    class DualMemBackend:
        def __init__(self):
            self.internal = bytearray(b'\x55' * 0x80000)
            self.external = bytearray(b'\xFF' * 0x4000)  # mapped at 0x70080000..0x70083FFF
            self.state = 2
            self.address = 0
            self.erased_order = []
            self.exits = 0

        def _slice(self, addr, length):
            if 0 <= addr < addr + length <= 0x80000:
                return self.internal, addr
            if flash.EXT_UI_BASE <= addr < addr + length <= flash.EXT_UI_BASE + len(self.external):
                return self.external, addr - flash.EXT_UI_BASE
            raise AssertionError(f'Out-of-bounds memory access {addr:#x}..{addr + length:#x}')

        def ctrl_transfer(self, handle, kind, request, value, index, buf, timeout):
            if kind == 0xa1 and request == 3:
                buf[:] = __import__('array').array('B', [0, 0, 0, 0, self.state, 0])
            elif kind == 0xa1 and request == 2:
                addr = self.address + (value - 2) * 4096
                mem, off = self._slice(addr, len(buf))
                data = bytearray(mem[off:off + len(buf)])
                if corrupt_ui and addr >= flash.EXT_UI_BASE:
                    data[0] ^= 0xFF
                buf[:] = __import__('array').array('B', data)
                self.state = 9
            elif request == 6:
                self.state = 2
            elif request == 1:
                if not buf:
                    self.exits += 1
                    self.state = 8
                elif value == 0 and buf[0] == 0x41:
                    addr = struct.unpack_from('<I', buf, 1)[0]
                    self.erased_order.append(addr)
                    mem, off = self._slice(addr, 4096)
                    mem[off:off + 4096] = b'\xff' * 4096
                    if addr < 0x80000:
                        self.internal[0x7f00:0x7f04] = struct.pack('<I', 0x55aaaa55)
                    self.state = 5
                elif value == 0 and buf[0] == 0x21:
                    self.address = struct.unpack_from('<I', buf, 1)[0]
                    self.state = 5
                elif value == 2:
                    mem, off = self._slice(self.address, 4096)
                    mem[off:off + 4096] = bytes(buf)
                    self.state = 5
                else:
                    raise AssertionError('Unexpected DFU request')
            else:
                raise AssertionError('Unexpected USB request')
            return len(buf)

    s = flash.Session.__new__(flash.Session)
    s.device = type('Device',(),{'idVendor':0x5542,'idProduct':0x1000})()
    s.backend = DualMemBackend()
    s.gate = flash.Gate(app_plan, extra_plans=(ui_plan,))
    s.gate.descriptors_ok = True
    s.handle = None

    # Before write: external UI header is blank FF -> returns None
    assert s.read_external_ui_header() is None

    if corrupt_ui:
        with pytest.raises(ValueError, match='Readback mismatch'):
            s.write()
        assert s.backend.exits == 0
    else:
        s.write()
        assert s.backend.exits == 1
        # External UI sectors were erased BEFORE internal App sectors
        assert s.backend.erased_order[0] == flash.EXT_UI_BASE
        assert s.backend.erased_order[-1] == 0x9000
        assert bytes(s.backend.external[:len(ui_plan.padded)]) == ui_plan.padded
        assert bytes(s.backend.internal[0x8000:0xa000]) == app_plan.padded
        # In a fresh DFU session (state=2 / dfuIDLE), the new external UI header is readable
        s.backend.state = 2
        assert s.read_external_ui_header() == ui_plan.banner

