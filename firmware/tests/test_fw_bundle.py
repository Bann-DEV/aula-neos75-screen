"""Unit tests for tools/fw_bundle.py (DFU 1.1 suffix CRC-32, multi-chip classification, .zip bundles, downloader)."""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import struct
import sys
import zipfile
import zlib

import pytest

REPO = Path(__file__).resolve().parents[2]
for p in (REPO / 'tools', REPO / 'firmware'):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import fw_bundle  # noqa: E402
import make_patch  # noqa: E402


def _add_dfu_suffix(payload: bytes, vid: int, pid: int, *, corrupt_crc: bool = False) -> bytes:
    head = struct.pack('<HHHH3sB', 0xFFFF, pid, vid, 0x0100, b'UFD', 16)
    crc = (zlib.crc32(payload + head) ^ 0xFFFFFFFF) & 0xFFFFFFFF
    if corrupt_crc:
        crc ^= 0x80
    return payload + head + struct.pack('<I', crc)


def _make_ui_bin(banner: str = 'LVGL ALL BIN VER NEOS 480*360       V1.0.1 2026-11-11 22:29:50',
                 body_size: int = 0x100, *, include_sig_entry: bool = True) -> bytes:
    count = 2 if include_sig_entry else 1
    data_base = 0x44 + count * 0x4C
    hdr = bytearray(data_base)
    b = banner.encode('ascii')
    hdr[:len(b)] = b
    struct.pack_into('<I', hdr, 0x40, count)
    struct.pack_into('<III', hdr, 0x44, 0, data_base, body_size)
    n0 = b'/mergeFontHeaderBinFile.bin'
    hdr[0x50:0x50 + len(n0)] = n0
    if include_sig_entry:
        struct.pack_into('<III', hdr, 0x44 + 0x4C, body_size, data_base, 16)
        n1 = b'/signature.bin'
        hdr[0x50 + 0x4C:0x50 + 0x4C + len(n1)] = n1
    payload = bytes(hdr) + b'\x5A' * body_size
    return _add_dfu_suffix(payload, 0x5542, 0x1000)


def _make_ihex(records: list[tuple[int, int, bytes]]) -> bytes:
    lines: list[str] = []
    for addr, rtype, data in records:
        rec = bytes([len(data), (addr >> 8) & 0xFF, addr & 0xFF, rtype]) + data
        cksum = (-sum(rec)) & 0xFF
        lines.append(':' + (rec + bytes([cksum])).hex().upper())
    return ('\r\n'.join(lines) + '\r\n').encode('ascii')


def test_dfu_suffix_parse_and_strip_crc32():
    payload = b'HELLO_NEOS75_DFU' * 8
    raw = _add_dfu_suffix(payload, 0x5542, 0x1000)
    suf = fw_bundle.parse_dfu_suffix(raw)
    assert suf is not None
    assert suf.vid_pid == '5542:1000'
    assert suf.crc_valid is True
    stripped, suf2 = fw_bundle.strip_dfu_suffix(raw)
    assert stripped == payload and suf2 == suf

    corrupt = _add_dfu_suffix(payload, 0x5542, 0x1000, corrupt_crc=True)
    suf_bad = fw_bundle.parse_dfu_suffix(corrupt)
    assert suf_bad is not None and suf_bad.crc_valid is False
    with pytest.raises(ValueError, match='CRC-32'):
        fw_bundle.strip_dfu_suffix(corrupt, require_valid_crc=True)
    assert fw_bundle.strip_dfu_suffix(corrupt, require_valid_crc=False)[0] == payload
    assert fw_bundle.parse_dfu_suffix(b'short') is None


def test_identify_all_five_official_artifact_kinds():
    # 1. Screen App (5542:1000)
    screen_payload = struct.pack('<II', 0x2000D1F0, 0x000081BD) + b'V1.0.3 Nov 11 2026 00:21:02\0' + b'\xFF' * 0x200
    screen_art = fw_bundle.identify_artifact(_add_dfu_suffix(screen_payload, 0x5542, 0x1000), source='screen.bin')
    assert screen_art.kind == 'screen_app'
    assert screen_art.dfu_vid_pid == '5542:1000' and screen_art.dfu_crc_valid is True
    assert screen_art.banner == 'V1.0.3 Nov 11 2026 00:21:02'
    assert screen_art.flash_address == 0x8000

    # 2. Screen UI (5542:1000 + LVGL ALL BIN VER header, including trailing /signature.bin)
    ui_raw = _make_ui_bin()
    ui_art = fw_bundle.identify_artifact(ui_raw, source='screen_ui.bin')
    assert ui_art.kind == 'screen_ui'
    assert ui_art.flash_address == 0x70080000
    assert '2026-11-11' in (ui_art.banner or '')

    # 3. Keyboard MCU (Artery AT32 2E3C:DF11 @ 0x08000000)
    kb_payload = struct.pack('<II', 0x20007168, 0x080002E9) + b'\x00' * 0x300
    kb_art = fw_bundle.identify_artifact(_add_dfu_suffix(kb_payload, 0x2E3C, 0xDF11), source='kb.bin')
    assert kb_art.kind == 'keyboard_mcu'
    assert kb_art.dfu_vid_pid == '2e3c:df11' and kb_art.flash_address == 0x08000000

    # 4. 2.4G Dongle (5542:0102)
    dongle_art = fw_bundle.identify_artifact(_add_dfu_suffix(b'\x6F\x10\x50\x60' + b'\x00' * 60, 0x5542, 0x0102), source='dongle.bin')
    assert dongle_art.kind == 'dongle' and dongle_art.dfu_vid_pid == '5542:0102'

    # 5. Bluetooth / 3-mode module (Intel HEX)
    hex_bytes = _make_ihex([
        (0x0000, 0x04, b'\x00\x01'),
        (0x1000, 0x00, b'\x11\x22\x33\x44'),
        (0x0000, 0x01, b''),
    ])
    ble_art = fw_bundle.identify_artifact(hex_bytes, source='ble.hex')
    assert ble_art.kind == 'ble_module'
    assert ble_art.payload_bytes == 4 and ble_art.flash_address == 0x11000

    # Invalid Intel HEX checksum rejected -> unknown
    bad_hex = hex_bytes.replace(b'11223344', b'11223345')
    assert fw_bundle.validate_intel_hex(bad_hex) is None
    assert fw_bundle.identify_artifact(bad_hex, source='bad.hex').kind == 'unknown'


def test_inspect_zip_bundle_and_safety_guards(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    zpath = tmp_path / 'neos75_bundle.zip'
    screen_payload = struct.pack('<II', 0x2000D1F0, 0x000081BD) + b'V1.0.3 Nov 11 2026 00:21:02\0' + b'\xFF' * 0x200
    with zipfile.ZipFile(zpath, 'w') as zf:
        zf.writestr('fw/screen_mcu.bin', _add_dfu_suffix(screen_payload, 0x5542, 0x1000))
        zf.writestr('fw/screen_ui.bin', _make_ui_bin())
        zf.writestr('fw/kb.bin', _add_dfu_suffix(struct.pack('<II', 0x20007168, 0x080002E9) + b'\0' * 0x300, 0x2E3C, 0xDF11))
        zf.writestr('fw/dongle.bin', _add_dfu_suffix(b'\x6F\x10\x50\x60' + b'\0' * 32, 0x5542, 0x0102))
        zf.writestr('fw/ble.hex', _make_ihex([(0x1000, 0x00, b'\xAA\xBB'), (0x0000, 0x01, b'')]))
        zf.writestr('__MACOSX/fw/._screen_mcu.bin', b'ignored')
        zf.writestr('fw/readme.txt', b'ignored')

    report = fw_bundle.inspect_bundle(zpath)
    kinds = {a.kind for a in report.artifacts}
    assert kinds == {'screen_app', 'screen_ui', 'keyboard_mcu', 'dongle', 'ble_module'}
    assert report.warnings == ()

    # CLI --json output works cleanly
    assert fw_bundle.main(['inspect', str(zpath), '--json']) == 0
    parsed = json.loads(capsys.readouterr().out)
    assert len(parsed['artifacts']) == 5

    # Zip-slip path rejected
    bad_zip = tmp_path / 'slip.zip'
    with zipfile.ZipFile(bad_zip, 'w') as zf:
        zf.writestr('../escape.bin', b'nope')
    with pytest.raises(ValueError, match='不安全路径'):
        fw_bundle.inspect_bundle(bad_zip)


def test_download_verified_asset_cache_and_sha_check(tmp_path: Path, monkeypatch):
    payload = b'OFFICIAL_FIRMWARE_BYTES' * 32
    expected_sha = hashlib.sha256(payload).hexdigest()
    cache = tmp_path / 'cache' / 'asset.bin'
    calls = {'n': 0}

    class FakeResp:
        def __init__(self, data: bytes):
            self._bio = io.BytesIO(data)
        def read(self, n=-1):
            return self._bio.read(n)
        def __enter__(self):
            return self
        def __exit__(self, *_):
            return False

    def fake_urlopen(req, timeout=60):
        calls['n'] += 1
        return FakeResp(payload)

    monkeypatch.setattr(fw_bundle.urllib.request, 'urlopen', fake_urlopen)

    got = fw_bundle.download_verified_asset('https://example.invalid/fw.bin', expected_sha, cache)
    assert got == payload and calls['n'] == 1 and cache.is_file()

    # Second call hits local verified cache without network I/O
    got2 = fw_bundle.download_verified_asset('https://example.invalid/fw.bin', expected_sha, cache)
    assert got2 == payload and calls['n'] == 1

    # Tampered SHA fails closed
    with pytest.raises(ValueError, match='SHA-256'):
        fw_bundle.download_verified_asset('https://example.invalid/fw.bin', '0' * 64, tmp_path / 'other.bin')

    # Size limit enforced
    with pytest.raises(ValueError, match='超过大小限制'):
        fw_bundle.download_verified_asset('https://example.invalid/fw.bin', expected_sha, max_bytes=16)


def test_make_patch_ui_pack_pairing():
    assert len(make_patch.UI_PACKS) >= 2
    factory = make_patch.target_by_name('factory_20260906_2318')
    cloud = make_patch.target_by_name('cloud_20260906_2047')
    beta = make_patch.target_by_name('beta_20261111_0021')
    assert factory.paired_ui_pack() == cloud.paired_ui_pack() == make_patch.ui_pack_by_name('ui_20260615')
    assert factory.paired_ui_pack().cdn_url is not None
    assert beta.paired_ui_pack() == make_patch.ui_pack_by_name('ui_20261111')
    assert beta.paired_ui_pack().cdn_url is None
