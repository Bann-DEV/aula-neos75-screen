"""Official AULA Neos75 firmware artifact & bundle inspector and verified downloader.

Pure Python standard-library foundation (`zlib.crc32`, `zipfile`, `hashlib`, `struct`, `urllib.request`)
shared by the DFU flasher, patcher, and future multi-chip official firmware updaters:
  - USB DFU 1.1 suffix parsing & IEEE CRC-32 validation (`zlib.crc32`)
  - External SPI flash LVGL UI pack header & subpack table validation (`0x70080000`)
  - Intel HEX validation for Bluetooth / 3-mode module firmware (`.hex`)
  - Single-file / directory / `.zip` official firmware bundle inspection with pairing checks
  - Streaming SHA-256-verified download with atomic local caching
"""
from __future__ import annotations

import argparse
from collections.abc import Callable
from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import struct
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
import zlib

# Allow sibling imports both from repository (`tools/` + `firmware/`) and packaged `resources/flasher/`.
_HERE = Path(__file__).resolve().parent
_FW_DIR = _HERE.parent / 'firmware'
if _FW_DIR.is_dir() and str(_FW_DIR) not in sys.path:
    sys.path.insert(0, str(_FW_DIR))

import make_patch  # noqa: E402

DFU_SUFFIX_LEN = 16
DFU_SIGNATURE = b'UFD'
UI_PACK_MAGIC = b'LVGL ALL BIN VER NEOS 480*360'
UI_PACK_HEADER_SIZE = 0x40
UI_PACK_DATA_BASE = 0x174

SCREEN_DFU_VID_PID = (0x5542, 0x1000)
KEYBOARD_DFU_VID_PID = (0x2E3C, 0xDF11)   # Artery AT32 USB DFU
DONGLE_DFU_VID_PID = (0x5542, 0x0102)     # Ubest 2.4G dongle USB DFU

_BUILD_BANNER_RE = re.compile(rb'V\d+\.\d+\.\d+ [A-Z][a-z]{2} [ \d]\d 20\d\d \d\d:\d\d:\d\d')

MAX_ARCHIVE_ENTRIES = 128
MAX_ENTRY_BYTES = 16 * 1024 * 1024  # 16 MiB cap (full external SPI flash size)


@dataclass(frozen=True)
class DfuSuffix:
    bcd_device: int
    id_product: int
    id_vendor: int
    bcd_dfu: int
    length: int
    crc: int
    crc_valid: bool

    @property
    def vid_pid(self) -> str:
        return f'{self.id_vendor:04x}:{self.id_product:04x}'


def parse_dfu_suffix(data: bytes) -> DfuSuffix | None:
    """Parse a USB DFU 1.1 trailing suffix and verify its IEEE CRC-32 using stdlib `zlib.crc32`."""
    if len(data) < DFU_SUFFIX_LEN:
        return None
    tail = data[-DFU_SUFFIX_LEN:]
    bcd_dev, id_prod, id_vend, bcd_dfu, sig, length, crc = struct.unpack('<HHHH3sBI', tail)
    if sig != DFU_SIGNATURE or length != DFU_SUFFIX_LEN:
        return None
    # USB DFU 1.1 §6.1: dwCRC is the bitwise complement of IEEE 802.3 CRC-32 over all preceding bytes.
    expected_crc = (zlib.crc32(data[:-4]) ^ 0xFFFFFFFF) & 0xFFFFFFFF
    return DfuSuffix(
        bcd_device=bcd_dev,
        id_product=id_prod,
        id_vendor=id_vend,
        bcd_dfu=bcd_dfu,
        length=length,
        crc=crc,
        crc_valid=(crc == expected_crc),
    )


def strip_dfu_suffix(data: bytes, *, require_valid_crc: bool = True) -> tuple[bytes, DfuSuffix | None]:
    """Strip a trailing USB DFU 1.1 suffix if present, optionally enforcing CRC-32 integrity."""
    suffix = parse_dfu_suffix(data)
    if suffix is None:
        return data, None
    if require_valid_crc and not suffix.crc_valid:
        raise ValueError(f'DFU 1.1 后缀 CRC-32 校验失败（VID:PID={suffix.vid_pid}），文件可能已损坏。')
    return data[:-DFU_SUFFIX_LEN], suffix


@dataclass(frozen=True)
class UiPackHeader:
    banner: str
    subpack_count: int
    subpacks: tuple[tuple[str, int, int], ...]  # (name, offset, size)


def parse_ui_pack_header(data: bytes) -> UiPackHeader | None:
    """Parse and sanity-check the 64-byte banner + subpack table of a Neos75 external UI pack."""
    if len(data) < UI_PACK_HEADER_SIZE + 4 or not data.startswith(UI_PACK_MAGIC):
        return None
    banner = data[:UI_PACK_HEADER_SIZE].split(b'\x00', 1)[0].decode('ascii', errors='replace').strip()
    count = struct.unpack_from('<I', data, UI_PACK_HEADER_SIZE)[0]
    if not (1 <= count <= 16):
        return None
    table_end = UI_PACK_HEADER_SIZE + 4 + count * 0x4C
    if table_end > len(data):
        return None
    entries: list[tuple[str, int, int]] = []
    for idx in range(count):
        off, hdr, size = struct.unpack_from('<III', data, 0x44 + idx * 0x4C)
        name_raw = data[0x50 + idx * 0x4C:0x50 + idx * 0x4C + 0x40].split(b'\x00', 1)[0]
        name = name_raw.decode('ascii', errors='replace').strip()
        base = hdr if hdr >= table_end else table_end
        abs_off = base + off
        # The trailing 16-byte `/signature.bin` entry coincides with the USB DFU 1.1 suffix,
        # which `dfu-util` strips when writing to external flash.
        is_trailing_sig = (name == '/signature.bin' and size == DFU_SUFFIX_LEN and abs_off == len(data))
        if not name or (not is_trailing_sig and abs_off + size > len(data)):
            return None
        entries.append((name, abs_off, size))
    return UiPackHeader(banner=banner, subpack_count=count, subpacks=tuple(entries))


@dataclass(frozen=True)
class IntelHexInfo:
    records: int
    data_bytes: int
    min_address: int
    max_address: int
    has_eof: bool


def validate_intel_hex(data: bytes) -> IntelHexInfo | None:
    """Validate standard Intel HEX text using stdlib hex decoding and two's-complement checksums."""
    if not data or not data.lstrip().startswith(b':'):
        return None
    try:
        text = data.decode('ascii')
    except UnicodeDecodeError:
        return None
    upper_addr = 0
    min_addr: int | None = None
    max_addr = 0
    data_bytes = 0
    records = 0
    has_eof = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if not line.startswith(':') or len(line) < 11 or (len(line) - 1) % 2 != 0:
            return None
        try:
            rec = bytes.fromhex(line[1:])
        except ValueError:
            return None
        count = rec[0]
        if len(rec) != count + 5 or (sum(rec) & 0xFF) != 0:
            return None
        addr = (rec[1] << 8) | rec[2]
        rtype = rec[3]
        records += 1
        if rtype == 0x00:  # Data
            abs_addr = upper_addr + addr
            if count:
                min_addr = abs_addr if min_addr is None else min(min_addr, abs_addr)
                max_addr = max(max_addr, abs_addr + count)
                data_bytes += count
        elif rtype == 0x01:  # EOF
            has_eof = True
        elif rtype == 0x02 and count == 2:  # Extended Segment Address
            upper_addr = ((rec[4] << 8) | rec[5]) << 4
        elif rtype == 0x04 and count == 2:  # Extended Linear Address
            upper_addr = ((rec[4] << 8) | rec[5]) << 16
        elif rtype in (0x03, 0x05):  # Start address records
            pass
        else:
            return None
    if not has_eof or data_bytes == 0 or min_addr is None:
        return None
    return IntelHexInfo(
        records=records,
        data_bytes=data_bytes,
        min_address=min_addr,
        max_address=max_addr,
        has_eof=has_eof,
    )


def _extract_build_banner(data: bytes) -> str | None:
    m = _BUILD_BANNER_RE.search(data)
    return m.group(0).decode('ascii') if m else None


def _looks_like_cortex_m_app(data: bytes, base: int, max_size: int) -> bool:
    if not (8 <= len(data) <= max_size):
        return False
    sp, reset = struct.unpack_from('<II', data)
    return (sp >> 24) == 0x20 and bool(reset & 1) and base <= (reset & ~1) < base + len(data)


@dataclass(frozen=True)
class ArtifactInfo:
    source: str
    kind: str                   # screen_app | screen_ui | keyboard_mcu | dongle | ble_module | unknown
    raw_bytes: int
    payload_bytes: int
    raw_sha256: str
    payload_sha256: str
    dfu_vid_pid: str | None = None
    dfu_crc_valid: bool | None = None
    banner: str | None = None
    known_name: str | None = None
    known_label: str | None = None
    paired_ui_pack: str | None = None
    flash_address: int | None = None
    notes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        d = asdict(self)
        if self.flash_address is not None:
            d['flash_address'] = f'0x{self.flash_address:08X}'
        d['notes'] = list(self.notes)
        return d


def identify_artifact(data: bytes, *, source: str = '') -> ArtifactInfo:
    """Classify a single official firmware file (`.bin` or `.hex`) without mutating anything."""
    raw_sha = hashlib.sha256(data).hexdigest()
    suffix = parse_dfu_suffix(data)
    payload = data[:-DFU_SUFFIX_LEN] if suffix is not None else data
    payload_sha = hashlib.sha256(payload).hexdigest()
    vid_pid = suffix.vid_pid if suffix is not None else None
    crc_valid = suffix.crc_valid if suffix is not None else None
    notes: list[str] = []
    if suffix is not None and not suffix.crc_valid:
        notes.append('DFU 1.1 后缀 CRC-32 校验失败')

    # 1. External Screen UI pack (`LVGL ALL BIN VER NEOS 480*360`, 0x70080000)
    ui_hdr = parse_ui_pack_header(payload)
    if ui_hdr is not None:
        matched_ui = next(
            (p for p in make_patch.UI_PACKS if raw_sha == p.raw_sha256 or payload_sha == p.payload_sha256),
            None,
        )
        return ArtifactInfo(
            source=source,
            kind='screen_ui',
            raw_bytes=len(data),
            payload_bytes=len(payload),
            raw_sha256=raw_sha,
            payload_sha256=payload_sha,
            dfu_vid_pid=vid_pid,
            dfu_crc_valid=crc_valid,
            banner=ui_hdr.banner,
            known_name=matched_ui.name if matched_ui else None,
            known_label=matched_ui.label if matched_ui else None,
            flash_address=matched_ui.address if matched_ui else 0x70080000,
            notes=tuple(notes),
        )

    # 2. Screen MCU App (`5542:1000`, 0x00008000)
    matched_target: make_patch.Target | None = None
    try:
        matched_target, _ = make_patch.detect_target(data)
    except ValueError:
        if suffix is not None and len(payload) <= make_patch.APP_SIZE:
            padded_stripped = payload + b'\xff' * (make_patch.APP_SIZE - len(payload))
            try:
                matched_target, _ = make_patch.detect_target(padded_stripped)
            except ValueError:
                matched_target = None

    is_screen_dfu = suffix is not None and (suffix.id_vendor, suffix.id_product) == SCREEN_DFU_VID_PID
    banner = _extract_build_banner(payload)
    if matched_target is not None or (is_screen_dfu and _looks_like_cortex_m_app(payload, make_patch.BASE, make_patch.APP_SIZE)):
        return ArtifactInfo(
            source=source,
            kind='screen_app',
            raw_bytes=len(data),
            payload_bytes=len(payload),
            raw_sha256=raw_sha,
            payload_sha256=payload_sha,
            dfu_vid_pid=vid_pid,
            dfu_crc_valid=crc_valid,
            banner=matched_target.build_string if matched_target else banner,
            known_name=matched_target.name if matched_target else None,
            known_label=(matched_target.label or matched_target.name) if matched_target else None,
            paired_ui_pack=matched_target.ui_pack if matched_target else None,
            flash_address=make_patch.BASE,
            notes=tuple(notes),
        )

    # 3. Keyboard main MCU (`2E3C:DF11` Artery AT32 DFU, 0x08000000)
    if (suffix is not None and (suffix.id_vendor, suffix.id_product) == KEYBOARD_DFU_VID_PID) or (
        _looks_like_cortex_m_app(payload, 0x08000000, 0x100000) and source.lower().endswith('.bin')
    ):
        return ArtifactInfo(
            source=source,
            kind='keyboard_mcu',
            raw_bytes=len(data),
            payload_bytes=len(payload),
            raw_sha256=raw_sha,
            payload_sha256=payload_sha,
            dfu_vid_pid=vid_pid,
            dfu_crc_valid=crc_valid,
            flash_address=0x08000000,
            notes=tuple(notes),
        )

    # 4. 2.4G wireless dongle (`5542:0102`)
    if suffix is not None and (suffix.id_vendor, suffix.id_product) == DONGLE_DFU_VID_PID:
        return ArtifactInfo(
            source=source,
            kind='dongle',
            raw_bytes=len(data),
            payload_bytes=len(payload),
            raw_sha256=raw_sha,
            payload_sha256=payload_sha,
            dfu_vid_pid=vid_pid,
            dfu_crc_valid=crc_valid,
            notes=tuple(notes),
        )

    # 5. Bluetooth / 3-mode module (Intel HEX `.hex`)
    hex_info = validate_intel_hex(data)
    if hex_info is not None:
        return ArtifactInfo(
            source=source,
            kind='ble_module',
            raw_bytes=len(data),
            payload_bytes=hex_info.data_bytes,
            raw_sha256=raw_sha,
            payload_sha256=raw_sha,
            flash_address=hex_info.min_address,
            notes=tuple(notes + [f'Intel HEX ({hex_info.records} records, 0x{hex_info.min_address:X}..0x{hex_info.max_address:X})']),
        )

    return ArtifactInfo(
        source=source,
        kind='unknown',
        raw_bytes=len(data),
        payload_bytes=len(payload),
        raw_sha256=raw_sha,
        payload_sha256=payload_sha,
        dfu_vid_pid=vid_pid,
        dfu_crc_valid=crc_valid,
        banner=banner,
        notes=tuple(notes),
    )


@dataclass(frozen=True)
class BundleReport:
    source: str
    artifacts: tuple[ArtifactInfo, ...]
    warnings: tuple[str, ...] = ()

    def by_kind(self, kind: str) -> tuple[ArtifactInfo, ...]:
        return tuple(a for a in self.artifacts if a.kind == kind)

    def to_dict(self) -> dict[str, object]:
        return {
            'source': self.source,
            'artifacts': [a.to_dict() for a in self.artifacts],
            'warnings': list(self.warnings),
        }


def _iter_bundle_files(path: Path) -> list[tuple[str, bytes]]:
    if not path.exists():
        raise FileNotFoundError(f'固件路径不存在：{path}')
    if path.is_file() and path.suffix.lower() == '.zip':
        items: list[tuple[str, bytes]] = []
        with zipfile.ZipFile(path, 'r') as zf:
            infos = [info for info in zf.infolist() if not info.is_dir()]
            if len(infos) > MAX_ARCHIVE_ENTRIES:
                raise ValueError(f'压缩包条目数过多（{len(infos)} > {MAX_ARCHIVE_ENTRIES}），已拒绝解析。')
            for info in infos:
                # Guard against zip-slip / macOS resource forks.
                norm = info.filename.replace('\\', '/')
                if norm.startswith('/') or '..' in norm.split('/'):
                    raise ValueError(f'压缩包包含不安全路径：{info.filename}')
                if any(part.startswith('.') or part == '__MACOSX' for part in norm.split('/')):
                    continue
                if Path(norm).suffix.lower() not in ('.bin', '.hex'):
                    continue
                if info.file_size > MAX_ENTRY_BYTES:
                    raise ValueError(f'压缩包条目过大（{info.filename}: {info.file_size} B > {MAX_ENTRY_BYTES} B）')
                data = zf.read(info)
                if len(data) > MAX_ENTRY_BYTES:
                    raise ValueError(f'解压条目超出上限：{info.filename}')
                items.append((norm, data))
        return items
    if path.is_file():
        if path.stat().st_size > MAX_ENTRY_BYTES:
            raise ValueError(f'固件文件过大（{path.stat().st_size} B > {MAX_ENTRY_BYTES} B）：{path}')
        return [(path.name, path.read_bytes())]
    if path.is_dir():
        items = []
        for child in sorted(path.rglob('*')):
            if not child.is_file() or child.suffix.lower() not in ('.bin', '.hex'):
                continue
            rel = child.relative_to(path).as_posix()
            if any(part.startswith('.') or part == '__MACOSX' for part in rel.split('/')):
                continue
            if child.stat().st_size > MAX_ENTRY_BYTES:
                raise ValueError(f'固件文件过大（{child.stat().st_size} B > {MAX_ENTRY_BYTES} B）：{child}')
            items.append((rel, child.read_bytes()))
            if len(items) > MAX_ARCHIVE_ENTRIES:
                raise ValueError(f'目录固件文件数过多（>{MAX_ARCHIVE_ENTRIES}）')
        return items
    raise ValueError(f'不支持的路径类型：{path}')


def load_bundle_bytes(path: Path) -> dict[str, bytes]:
    """Read all candidate `.bin`/`.hex` entries from a single file, directory, or `.zip`."""
    return dict(_iter_bundle_files(path))


def inspect_bundle(path: Path) -> BundleReport:
    """Inspect a firmware file, folder, or official `.zip` archive and check Screen App/UI pairing."""
    entries = _iter_bundle_files(path)
    artifacts = tuple(identify_artifact(data, source=name) for name, data in entries)
    warnings: list[str] = []

    for art in artifacts:
        if art.dfu_crc_valid is False:
            warnings.append(f'{art.source}：DFU 1.1 后缀 CRC-32 校验失败，文件可能已损坏。')

    apps = [a for a in artifacts if a.kind == 'screen_app']
    uis = [a for a in artifacts if a.kind == 'screen_ui']
    if len(apps) > 1:
        warnings.append(f'发现多个屏幕主控固件（{len(apps)} 个），请确认来源。')
    if len(uis) > 1:
        warnings.append(f'发现多个屏幕 UI 资源包（{len(uis)} 个），请确认来源。')
    if len(apps) == 1 and apps[0].paired_ui_pack:
        expected_ui = apps[0].paired_ui_pack
        if uis and all(u.known_name != expected_ui for u in uis):
            found = ', '.join(u.known_name or u.banner or u.source for u in uis)
            warnings.append(f'屏幕主控 {apps[0].known_name} 配套 UI 为 {expected_ui}，但包内 UI 为：{found}。')

    return BundleReport(source=str(path), artifacts=artifacts, warnings=tuple(warnings))


def download_verified_asset(
    url: str,
    expected_sha256: str,
    cache_path: Path | None = None,
    *,
    max_bytes: int = 8 * 1024 * 1024,
    timeout: float = 60.0,
    label: str = '官方固件',
    check_cancelled: Callable[[], None] | None = None,
) -> bytes:
    """Fetch a remote official firmware file with local cache reuse and strict SHA-256 verification."""
    expected = expected_sha256.lower().strip()
    if cache_path is not None and cache_path.is_file():
        try:
            cached = cache_path.read_bytes()
            if len(cached) <= max_bytes and hashlib.sha256(cached).hexdigest() == expected:
                return cached
        except OSError:
            pass

    if check_cancelled is not None:
        check_cancelled()
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
    buf = bytearray()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - caller supplies verified official URL
            while True:
                if check_cancelled is not None:
                    check_cancelled()
                chunk = resp.read(65536)
                if not chunk:
                    break
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    raise ValueError(f'下载的{label}超过大小限制（>{max_bytes} 字节），已中止。')
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ValueError(f'下载{label}失败（{exc}）。请检查网络连接后重试。') from exc

    raw = bytes(buf)
    actual_sha = hashlib.sha256(raw).hexdigest()
    if actual_sha != expected:
        raise ValueError(
            f'下载的{label} SHA-256（{actual_sha}）与已验证摘要（{expected}）不一致，已安全中止。'
        )
    if cache_path is not None:
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(dir=cache_path.parent, suffix='.part')
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(fd, 'wb') as fh:
                    fh.write(raw)
                tmp_path.replace(cache_path)
            finally:
                tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
    return raw


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description='Inspect official AULA Neos75 firmware files or .zip bundles.')
    sub = ap.add_subparsers(dest='cmd', required=True)
    p_ins = sub.add_parser('inspect', help='Inspect a .bin/.hex file, folder, or .zip archive')
    p_ins.add_argument('path', type=Path)
    p_ins.add_argument('--json', action='store_true', dest='as_json')
    args = ap.parse_args(argv)

    report = inspect_bundle(args.path)
    if args.as_json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(f'Source: {report.source}')
        for art in report.artifacts:
            known = f' -> {art.known_name} ({art.known_label})' if art.known_name else ''
            addr = f' @0x{art.flash_address:08X}' if art.flash_address is not None else ''
            vid = f' DFU={art.dfu_vid_pid}' if art.dfu_vid_pid else ''
            print(f'  [{art.kind:12s}] {art.source}{addr}{vid}{known}')
            print(f'                 raw={art.raw_bytes}B ({art.raw_sha256[:16]}…) payload={art.payload_bytes}B ({art.payload_sha256[:16]}…)')
            if art.banner:
                print(f'                 banner={art.banner}')
        for w in report.warnings:
            print(f'  WARN: {w}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
