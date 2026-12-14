"""Build deterministic patches for supported stock firmware builds, without USB access."""
from __future__ import annotations
import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import sys
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent
# The stock-firmware backup of this keyboard: the folder in NEOS75_BACKUP, else ~/Tools/aula_neos75_backup.
BACKUP = Path(os.environ.get('NEOS75_BACKUP') or Path.home() / 'Tools' / 'aula_neos75_backup') / 'app_8000_7F000.bin'
BASE, APP_SIZE, CODE = 0x8000, 0x77000, 0x4ab00
PATCH_VERSION = 4


@dataclass(frozen=True)
class Target:
    name: str
    build_string: str
    sha256: str                # full 0x77000 app-region dump SHA-256
    raw_sha256: str | None     # optional raw unpadded DFU file SHA-256
    content_end: int
    approved_release_sha256: str
    known_patch_images: tuple[tuple[int, str], ...]   # (trimmed_length, sha256)
    known_bootloader_stable_shas: tuple[str, ...]     # sha256(boot[:0x7f00] + boot[0x7f10:])
    hooks: tuple[tuple[str, int, str, str, str], ...]
    init_table: tuple[int, str]
    calls: tuple[tuple[str, int, str, str], ...]
    addrs: dict[str, int]
    code_addr: int = CODE                        # Flash VA where appended runtime (.text) begins (must be >= content_end)
    label: str = ''                              # Human-readable target display name for UI/CLI
    cdn_url: str | None = None                   # Optional official AULA CDN URL for verified stock download
    alt_stock_sha256: str | None = None          # Optional alternate 0x77000 SHA-256 (e.g. dfu-util stripped 16-byte DFU suffix)
    alt_content_end: int | None = None           # Content end VA for `alt_stock_sha256` (defaults to `content_end`)
    alt_approved_release_sha256: str | None = None  # Approved release SHA-256 when built on `alt_stock_sha256`
    ui_pack: str | None = None                   # Paired external SPI flash UI pack name in `UI_PACKS`

    @property
    def stock_shas(self) -> tuple[str, ...]:
        return (self.sha256, self.alt_stock_sha256) if self.alt_stock_sha256 else (self.sha256,)

    @property
    def approved_release_shas(self) -> tuple[str, ...]:
        if self.alt_approved_release_sha256:
            return (self.approved_release_sha256, self.alt_approved_release_sha256)
        return (self.approved_release_sha256,)

    def stock_content_end(self, padded_stock: bytes) -> int:
        if self.alt_stock_sha256 and digest(padded_stock) == self.alt_stock_sha256:
            return self.alt_content_end or self.content_end
        return self.content_end

    def paired_ui_pack(self) -> UiPack | None:
        return ui_pack_by_name(self.ui_pack) if self.ui_pack else None


@dataclass(frozen=True)
class UiPack:
    """Official external SPI NOR UI resource pack (flashed at 0x70080000 via screen DFU)."""
    name: str
    label: str
    banner: str                                  # 64-byte header banner stripped of trailing NULs/whitespace
    raw_sha256: str                              # SHA-256 of official downloadable .bin (including 16-byte DFU suffix)
    payload_sha256: str                          # SHA-256 of payload written to flash (DFU suffix stripped)
    payload_bytes: int
    address: int = 0x70080000
    cdn_url: str | None = None


UI_PACKS: tuple[UiPack, ...] = (
    UiPack(
        name='ui_20260615',
        label='官方出厂/云端 UI 资源包（ID 419）',
        banner='LVGL ALL BIN VER NEOS 480*360       V1.0.1 2026-06-15 22:05:24',
        raw_sha256='5da483d3b31f48e9dc6c64ca66487aa6b7d7c84492d05726ac99feff337d94dc',
        payload_sha256='c0b85d975877dab3e3112bc3207b7ae03288ce9a8c6ced6d42e8ba177d005f2e',
        payload_bytes=2441500,
        cdn_url='https://hubapi.aulacn.com/user/BIN/getFile/419',
    ),
    UiPack(
        name='ui_20261111',
        label='2026-11 内测 UI 资源包',
        banner='LVGL ALL BIN VER NEOS 480*360       V1.0.1 2026-11-11 22:29:50',
        raw_sha256='efb754728c085a5bf78a812e9b18e8065a35e01e0bfc9025b482856ecf1c2e3c',
        payload_sha256='1d7c6acf484c9d14383892ee4311830a55068f79b6d856394fca16722eb60cb3',
        payload_bytes=2415336,
        cdn_url=None,
    ),
)


def ui_pack_by_name(name: str) -> UiPack:
    for pack in UI_PACKS:
        if pack.name == name:
            return pack
    raise ValueError(f'Unknown UI pack: {name}')


FACTORY_BOOTLOADER_STABLE_SHA = 'ae48c2571957ae42b9569fc96bcd959acafaa18a3e37be181a4c55b8e106b38e'


TARGETS: tuple[Target, ...] = (
    Target(
        name='factory_20260906_2318',
        build_string='V1.0.3 Sep  6 2026 23:18:16',
        sha256='66679ff2cb06ab5a5e47673f679e14e68bf2082fb6401b3808ca58d7f2e1a40c',
        raw_sha256=None,
        content_end=0x4aacc,
        approved_release_sha256='a568158e861650bee8a53133ca2d0edef513837d7e81bc08eb4b5bb6856a3b3d',
        known_patch_images=(
            (279912, 'a568158e861650bee8a53133ca2d0edef513837d7e81bc08eb4b5bb6856a3b3d'),  # v4 release
            (279864, '92e50c5fc86697659f3d1b993e9ec6c88e48a54c26038d9e289b8c4c6fcf8c2f'),  # v4 dev
            (279912, '5b3a193ccf52c86757600d93e9f4163bbcc6138e48c6c027fbbb5f976dc8155c'),  # v3m candidate release (hw-verified)
            (278856, '209be02c12840aca1c424a83148292fb93a21b305d17b9787bc5c4137d836f73'),  # v3l release
            (278808, '9603501245dae82325018407487ba7f2741c3a9d10952a4f285c68e082a3ca09'),  # v3l dev
            (278712, '2710bdd4c309d2a28f9f80023c8ffe3301336656e379b418259a069de60caabd'),  # v3k release
            (278664, '1cb11444d4599fa0111c570f155c227c6a8f67675db26a5a2eb828e24873cc09'),  # v3k dev
        ),
        known_bootloader_stable_shas=(FACTORY_BOOTLOADER_STABLE_SHA,),
        hooks=(
            ('ba', 0x31e6c, 'b0b582b0', 'rt_ba', 'stock_ba'),
            ('usb', 0x1cd9c, '2de9f041', 'rt_usb', 'stock_usb'),
            ('gui_timer', 0x3423c, 'f0b581b0', 'rt_gui', 'stock_poll'),
            ('static_image', 0x11914, '2de9f041', 'rt_static', 'stock_static'),
            ('animation', 0x338bc, '2de9f047', 'rt_anim', 'stock_anim'),
            ('resource_jpeg', 0x3230c, '2de9f04f', 'rt_resource', 'stock_resource'),
            ('page_switch', 0x3c128, '2de9f047', 'rt_page', 'stock_page'),
        ),
        init_table=(0x48248, '11e00200'),
        calls=(
            ('heap_reserve_call', 0x26552, '06f09bf9', 'rt_heap'),
            ('static_save_call', 0x11ab2, '05f0b3ff', 'rt_static_save'),
            ('status_save_call', 0x3379c, 'e4f71cf9', 'rt_status_save'),
            ('key_gui_call', 0x1d268, 'fff714ff', 'rt_key'),
        ),
        addrs={
            'ADDR_RX': 0x800d4200,
            'ADDR_RGB_BASE': 0x800fe604,
            'ADDR_TICKS': 0x20003a54,
            'ADDR_UPLOAD_BUSY1': 0x20004758,
            'ADDR_UPLOAD_BUSY2': 0x20004768,
            'ADDR_CUR_PAGE': 0x200044ad,
            'ADDR_PAGE_BUSY': 0x200044ae,
            'ADDR_RES_COOKIE': 0x2000bd94,
            'ADDR_GUI_CTX': 0x2000349c,
            'ADDR_PAGE_GATE': 0x2000bf77,
            'ADDR_STATUS_SAVE_BUF': 0x2000466d,
            'ADDR_KB_TELEMETRY': 0x20004660,
            'ADDR_JPEG_DONE': 0x20003662,
            'FN_HEAP_INIT': 0x2c88c,
            'FN_LV_OBJ_CREATE': 0x26dd4,
            'FN_LV_OBJ_SET_SIZE': 0x2a770,
            'FN_LV_CLEAR_INSETS': 0x2aa60,
            'FN_LV_SET_SCROLLBAR': 0x2a744,
            'FN_LV_SET_BG_OPA': 0x2a9d4,
            'FN_LV_SET_BG_COLOR': 0x2a9b4,
            'FN_LV_SET_BG_GRAD': 0x2a9c4,
            'FN_LV_IMG_CREATE': 0x2412c,
            'FN_LV_OBJ_SET_POS': 0x2a6e8,
            'FN_LV_OBJ_ADD_FLAG': 0x26798,
            'FN_LV_OBJ_CLEAR_FLAG': 0x26cb8,
            'FN_LV_SCR_ACT': 0x2b114,
            'FN_LV_SCR_LOAD': 0x2b120,
            'FN_LV_OBJ_INVAL': 0x29558,
            'FN_LV_OBJ_INVAL_AREA': 0x295a4,
            'FN_LV_CACHE_INVAL': 0x23fa0,
            'FN_CLOSE_COOKIE': 0x235d4,
            'FN_LV_IMG_SET_SRC': 0x24e78,
            'FN_STOP_ANIM1': 0x33f64,
            'FN_STOP_ANIM2': 0x33f80,
            'FN_STOP_ANIM3': 0x33f88,
            'FN_STOCK_KEY': 0x1d094,
            'FN_STATIC_SAVE': 0x17a1c,
            'FN_STATUS_SAVE': 0x179d8,
            'FN_KEY_PUSH': 0x1cd4c,
            'FN_JPEG_DECODE': 0x1cb88,
            'FN_USB_SEND': 0x32034,
            'FN_TRIAL_CONFIRM': 0x2e010,
            'FN_POLL_ACTIVE': 0x33fa4,
        },
        code_addr=0x4ab00,
        label='出厂预装版',
        ui_pack='ui_20260615',
    ),
    Target(
        name='cloud_20260906_2047',
        build_string='V1.0.3 Sep  6 2026 20:47:09',
        sha256='74f2fa47a76206526ade19dc66c398fa18dbfecf779c008b4470cf63706a726b',
        raw_sha256='0deb0afce2e5846e2b90336d331361eb70c089a4ea95ca783be70b17c82f8cc0',
        content_end=0x4a7d0,
        approved_release_sha256='603491195d19e307179f1196436b3b866d3653d2b0afffb4fca534f648612955',
        known_patch_images=(
            (279912, '603491195d19e307179f1196436b3b866d3653d2b0afffb4fca534f648612955'),  # v4 cloud 420 release
            (279864, 'bec874e5d38454a1953996ec2e09123d2e35725a4ca6b45d06c17fc34ef31e16'),  # v4 cloud 420 dev
            (278856, 'f3a6b3825c9b4254918a604ba888a429eaf88a40dda3ee994e2c194c0d28c86f'),  # v3l cloud 420 release
            (278808, '6e069851a49dc14cc7e06fa4e55bac8f179902bff4d317ed8796b5b339c66bb7'),  # v3l cloud 420 dev
        ),
        known_bootloader_stable_shas=(FACTORY_BOOTLOADER_STABLE_SHA,),
        hooks=(
            ('ba', 0x31cc0, 'b0b582b0', 'rt_ba', 'stock_ba'),
            ('usb', 0x1cd38, '2de9f041', 'rt_usb', 'stock_usb'),
            ('gui_timer', 0x34080, 'f0b581b0', 'rt_gui', 'stock_poll'),
            ('static_image', 0x1191c, '2de9f041', 'rt_static', 'stock_static'),
            ('animation', 0x33700, '2de9f047', 'rt_anim', 'stock_anim'),
            ('resource_jpeg', 0x32168, '2de9f04f', 'rt_resource', 'stock_resource'),
            ('page_switch', 0x3beb0, '2de9f047', 'rt_page', 'stock_page'),
        ),
        init_table=(0x47f9c, '35df0200'),
        calls=(
            ('heap_reserve_call', 0x2649e, '06f099f9', 'rt_heap'),
            ('static_save_call', 0x11ab2, '05f0c1ff', 'rt_static_save'),
            ('status_save_call', 0x335e0, 'e4f708fa', 'rt_status_save'),
            ('key_gui_call', 0x1d204, 'fff714ff', 'rt_key'),
        ),
        addrs={
            'ADDR_RX': 0x800d4200,
            'ADDR_RGB_BASE': 0x800fe604,
            'ADDR_TICKS': 0x20003a2c,
            'ADDR_UPLOAD_BUSY1': 0x20004730,
            'ADDR_UPLOAD_BUSY2': 0x20004740,
            'ADDR_CUR_PAGE': 0x20004485,
            'ADDR_PAGE_BUSY': 0x20004486,
            'ADDR_RES_COOKIE': 0x2000bd6c,
            'ADDR_GUI_CTX': 0x20003478,
            'ADDR_PAGE_GATE': 0x2000bf4f,
            'ADDR_STATUS_SAVE_BUF': 0x20004645,
            'ADDR_KB_TELEMETRY': 0x20004638,
            'ADDR_JPEG_DONE': 0x2000363e,
            'FN_HEAP_INIT': 0x2c7d4,
            'FN_LV_OBJ_CREATE': 0x26d18,
            'FN_LV_OBJ_SET_SIZE': 0x2a6b4,
            'FN_LV_CLEAR_INSETS': 0x2a9a4,
            'FN_LV_SET_SCROLLBAR': 0x2a688,
            'FN_LV_SET_BG_OPA': 0x2a918,
            'FN_LV_SET_BG_COLOR': 0x2a8f8,
            'FN_LV_SET_BG_GRAD': 0x2a908,
            'FN_LV_IMG_CREATE': 0x24078,
            'FN_LV_OBJ_SET_POS': 0x2a62c,
            'FN_LV_OBJ_ADD_FLAG': 0x266e4,
            'FN_LV_OBJ_CLEAR_FLAG': 0x26bfc,
            'FN_LV_SCR_ACT': 0x2b05c,
            'FN_LV_SCR_LOAD': 0x2b068,
            'FN_LV_OBJ_INVAL': 0x2949c,
            'FN_LV_OBJ_INVAL_AREA': 0x294e8,
            'FN_LV_CACHE_INVAL': 0x23eec,
            'FN_CLOSE_COOKIE': 0x2351c,
            'FN_LV_IMG_SET_SRC': 0x24dc4,
            'FN_STOP_ANIM1': 0x33da8,
            'FN_STOP_ANIM2': 0x33dc4,
            'FN_STOP_ANIM3': 0x33dcc,
            'FN_STOCK_KEY': 0x1d030,
            'FN_STATIC_SAVE': 0x17a38,
            'FN_STATUS_SAVE': 0x179f4,
            'FN_KEY_PUSH': 0x1cce8,
            'FN_JPEG_DECODE': 0x1cb24,
            'FN_USB_SEND': 0x31e88,
            'FN_TRIAL_CONFIRM': 0x2df34,
            'FN_POLL_ACTIVE': 0x33de8,
        },
        code_addr=0x4ab00,
        label='官方云端版（ID 420）',
        cdn_url='https://hubapi.aulacn.com/user/BIN/getFile/420',
        ui_pack='ui_20260615',
    ),
    Target(
        name='beta_20261111_0021',
        build_string='V1.0.3 Nov 11 2026 00:21:02',
        sha256='04f51db018753ea54293b880d8f15790afa4c504e2d5b1bc9e4fc29c2f014cc8',
        raw_sha256='8c35d5d73bb041713bd7f1df8e3b19b0c58c9e7a52213ed709bbf606e41ef87c',
        content_end=0x687dc,
        approved_release_sha256='594f7971888d7d8ad94031e8190adb41fe1ce8d5390d02d6dc089ca55f0e16b8',
        known_patch_images=(
            # v4 release on full-DFU-suffix stock (GCC 14.3.1, code_addr 0x68800, 6840 B)
            (402104, '594f7971888d7d8ad94031e8190adb41fe1ce8d5390d02d6dc089ca55f0e16b8'),
            # v4 release on dfu-util-stripped stock (ubest_toolbox strips trailing 16-byte DFU 1.1 suffix)
            (402104, '01b7e7acf69ffaf88d2a4826d979735a78c609239dec42cfebae6c4f65aa244e'),
            # v4 dev on full-DFU-suffix stock (GCC 14.3.1, code_addr 0x68800, 6792 B)
            (402056, '79bb98df08a4ebe6df5364288867d0c5c45b926b16bdf4eaf93ed472d2c2042b'),
            # v4 dev on dfu-util-stripped stock
            (402056, '24134eee53a64537af63c3f8c2e98e330ebbd8b4cbd463c38395eabdef6058d0'),
        ),
        known_bootloader_stable_shas=(FACTORY_BOOTLOADER_STABLE_SHA,),
        hooks=(
            ('ba', 0x32588, 'b0b582b0', 'rt_ba', 'stock_ba'),
            ('usb', 0x1d0fc, '2de9f041', 'rt_usb', 'stock_usb'),
            ('gui_timer', 0x35068, 'f0b581b0', 'rt_gui', 'stock_poll'),
            ('static_image', 0x11be0, '2de9f041', 'rt_static', 'stock_static'),
            ('animation', 0x34640, '2de9f047', 'rt_anim', 'stock_anim'),
            ('resource_jpeg', 0x32a4c, '2de9f04f', 'rt_resource', 'stock_resource'),
            ('page_switch', 0x3d228, '2de9f047', 'rt_page', 'stock_page'),
        ),
        init_table=(0x65f6c, '95e60200'),
        calls=(
            ('heap_reserve_call', 0x26aa6, '06f033fa', 'rt_heap'),
            ('status_save_call', 0x34520, 'e3f7f4fb', 'rt_status_save'),
            ('key_gui_call', 0x1d612, 'fff7effe', 'rt_key'),
            ('a5_route_call', 0x4029e, 'cff761ff', 'rt_usb_a5'),
        ),
        addrs={
            'ADDR_RX': 0x800d4200,
            'ADDR_RGB_BASE': 0x800fe604,
            'ADDR_TICKS': 0x20003a54,
            'ADDR_UPLOAD_BUSY1': 0x20004798,
            'ADDR_UPLOAD_BUSY2': 0x200047a8,
            'ADDR_CUR_PAGE': 0x200044b1,
            'ADDR_PAGE_BUSY': 0x200044b2,
            'ADDR_RES_COOKIE': 0x2000c9f4,
            'ADDR_GUI_CTX': 0x2000349c,
            'ADDR_PAGE_GATE': 0x2000cc17,
            'ADDR_STATUS_SAVE_BUF': 0x20004695,
            'ADDR_KB_TELEMETRY': 0x20004688,
            'ADDR_JPEG_DONE': 0x2000365a,
            'OFF_ANIM3_SCR': 0xdc,
            'OFF_ANIM3_TMR': 0xfc,
            'FN_HEAP_INIT': 0x2cf10,
            'FN_LV_OBJ_CREATE': 0x27328,
            'FN_LV_OBJ_SET_SIZE': 0x2ad0c,
            'FN_LV_CLEAR_INSETS': 0x2afbc,
            'FN_LV_SET_SCROLLBAR': 0x2ace0,
            'FN_LV_SET_BG_OPA': 0x2af30,
            'FN_LV_SET_BG_COLOR': 0x2af10,
            'FN_LV_SET_BG_GRAD': 0x2af20,
            'FN_LV_IMG_CREATE': 0x244c0,
            'FN_LV_OBJ_SET_POS': 0x2ac84,
            'FN_LV_OBJ_ADD_FLAG': 0x26cec,
            'FN_LV_OBJ_CLEAR_FLAG': 0x2720c,
            'FN_LV_SCR_ACT': 0x2b798,
            'FN_LV_SCR_LOAD': 0x2b7a4,
            'FN_LV_OBJ_INVAL': 0x29af4,
            'FN_LV_OBJ_INVAL_AREA': 0x29b40,
            'FN_LV_CACHE_INVAL': 0x24334,
            'FN_CLOSE_COOKIE': 0x23968,
            'FN_LV_IMG_SET_SRC': 0x2520c,
            'FN_STOP_ANIM1': 0x34d90,
            'FN_STOP_ANIM2': 0x34dac,
            'FN_STOP_ANIM3': 0x34db4,
            'FN_STOCK_KEY': 0x1d3f4,
            'FN_STATIC_SAVE': 0x17d50,
            'FN_STATUS_SAVE': 0x17d0c,
            'FN_KEY_PUSH': 0x1d0ac,
            'FN_JPEG_DECODE': 0x1cee8,
            'FN_USB_SEND': 0x32774,
            'FN_TRIAL_CONFIRM': 0x2e694,
            'FN_POLL_ACTIVE': 0x34dd0,
            'FN_A5_ROUTE': 0x10164,
        },
        code_addr=0x68800,
        label='2026-11 内测版',
        cdn_url=None,
        # Official ubest_toolbox (dfu-util) strips the 16-byte USB DFU 1.1 suffix before writing to flash.
        alt_stock_sha256='c9ee32bb7ba8a75d92153420c7b4108f909c2499fc09d312830bd681e8c10376',
        alt_content_end=0x687cc,
        alt_approved_release_sha256='01b7e7acf69ffaf88d2a4826d979735a78c609239dec42cfebae6c4f65aa244e',
        ui_pack='ui_20261111',
    ),
)

# Backwards-compatible aliases for the original factory target.
SHA256 = TARGETS[0].sha256
CONTENT_END = TARGETS[0].content_end
HOOKS = TARGETS[0].hooks
SUPPORTED_SHAS = {sha: t for t in TARGETS for sha in t.stock_shas}


def target_by_name(name: str) -> Target:
    for t in TARGETS:
        if t.name == name:
            return t
    raise ValueError(f'Unknown target: {name}')


def digest(data):
    return hashlib.sha256(data).hexdigest()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def detect_target(data: bytes) -> tuple[Target, bytes]:
    """Identify which supported stock firmware `data` is (full 0x77000 dump or raw DFU image).
    Returns `(target, padded_0x77000_bytes)`; raises ValueError for any unknown image."""
    h = digest(data)
    for i, t in enumerate(TARGETS):
        expected_shas = (SHA256,) if i == 0 else t.stock_shas
        if len(data) == APP_SIZE and h in expected_shas:
            return t, data
        if t.raw_sha256 and len(data) == t.content_end - BASE and h == t.raw_sha256:
            padded = data + b'\xff' * (APP_SIZE - len(data))
            require(digest(padded) == t.sha256, f'Padded SHA-256 mismatch for {t.name}')
            return t, padded
    supported = ', '.join(f'{t.name} ({t.build_string}, {t.sha256[:12]})' for t in TARGETS)
    raise ValueError(f'Installed backup SHA-256 mismatch: {h} (len {len(data)}); supported: {supported}')


def check_input(data) -> tuple[Target, bytes]:
    target, padded = detect_target(data)
    end = target.stock_content_end(padded)
    require(all(x == 255 for x in padded[end-BASE:]), 'Unexpected data after installed image')
    for name, address, expected, *_ in target.hooks:
        check_bytes(padded, address, bytes.fromhex(expected), name)
    check_bytes(padded, target.init_table[0], bytes.fromhex(target.init_table[1]), 'init_table')
    for name, address, expected, _ in target.calls:
        check_bytes(padded, address, bytes.fromhex(expected), name)
    return target, padded


def check_bytes(data, address, expected, name):
    got = data[address-BASE:address-BASE+len(expected)]
    require(got == expected, f'{name} original bytes mismatch at 0x{address:x}: {got.hex()} != {expected.hex()}')


def unpatch_to_stock(device_app: bytes) -> tuple[Target, bytes, str]:
    """Recover only the known patch slots and runtime area of a full DFU snapshot."""
    require(len(device_app) == APP_SIZE, '需要完整的 0x77000 字节 App 闪存快照')
    for target in TARGETS:
        code_off = target.code_addr - BASE
        erased_tail = b'\xff' * (APP_SIZE - code_off)
        has_tail = device_app[code_off:] != erased_tail
        max_end = max(target.content_end, target.alt_content_end or target.content_end)
        gap = device_app[max_end - BASE:code_off]
        if gap != b'\xff' * len(gap):
            continue
        candidate = bytearray(device_app)
        slots = [(addr, original) for _, addr, original, *_ in (*target.hooks, *target.calls)]
        slots.append(target.init_table)
        slots_changed = False
        for address, original in slots:
            off = address - BASE
            expected = bytes.fromhex(original)
            if candidate[off:off + 4] != expected:
                candidate[off:off + 4] = expected
                slots_changed = True
        candidate[code_off:] = erased_tail
        if digest(candidate) in target.stock_shas:
            _, stock = check_input(bytes(candidate))
            kind = 'patched' if slots_changed else ('stock_with_tail' if has_tail else 'stock')
            return target, stock, kind
    raise ValueError('无法从设备 App 重建与受支持原厂 SHA-256 完全一致的镜像')


def branch(source, target, link=False):
    """Encode an ARMv7-M 32-bit Thumb-2 B.W (T4) or BL (T1) PC-relative branch instruction."""
    offset = (target & ~1) - (source + 4)
    require((offset & 1) == 0 and -0x1000000 <= offset <= 0xFFFFFE,
            f'Hook branch out of Thumb-2 range: 0x{source:08x} -> 0x{target:08x}')
    s = (offset >> 24) & 1
    i1 = (offset >> 23) & 1
    i2 = (offset >> 22) & 1
    j1 = (1 ^ i1 ^ s) & 1
    j2 = (1 ^ i2 ^ s) & 1
    imm10 = (offset >> 12) & 0x3FF
    imm11 = (offset >> 1) & 0x7FF
    hw1 = 0xF000 | (s << 10) | imm10
    hw2 = (0xD000 if link else 0x9000) | (j1 << 13) | (j2 << 11) | imm11
    return struct.pack('<HH', hw1, hw2)


def toolchain_dir() -> Path:
    override = os.environ.get('NEOS75_TOOLCHAIN')
    return Path(override).expanduser().resolve() if override else (ROOT / 'toolchain')


def prebuilt_dir() -> Path:
    override = os.environ.get('NEOS75_PREBUILT')
    return Path(override).expanduser().resolve() if override else (ROOT.parent / 'prebuilt')


def tool_name(tool: str) -> str:
    return 'arm-none-eabi-' + tool + ('.exe' if sys.platform == 'win32' else '')


def compiler() -> Path:
    directory = toolchain_dir()
    path = directory / 'bin' / tool_name('gcc')
    if sys.platform != 'win32' and not os.environ.get('NEOS75_TOOLCHAIN') and not directory.exists():
        found = shutil.which(tool_name('gcc'))
        if found:
            path = Path(found)
    require(path.is_file(), f'缺少 Arm GNU 14.3.Rel1 工具链：{path}')
    for tool in ('nm', 'objcopy'):
        require(path.with_name(tool_name(tool)).is_file(), f'Incomplete Arm GNU toolchain: missing {tool}')
    return path


def _expected_patch_slots(target: Target) -> list[tuple[str, int, str]]:
    slots: list[tuple[str, int, str]] = [
        (name, address, expected) for name, address, expected, *_ in target.hooks
    ]
    slots.append(('init_table', target.init_table[0], target.init_table[1]))
    slots.extend((name, address, expected) for name, address, expected, _ in target.calls)
    return slots


def _compute_patch_entries(target: Target, symbols: dict[str, int]) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    for name, address, expected, fn_name, _ in target.hooks:
        new = branch(address, symbols[fn_name])
        require(len(bytes.fromhex(expected)) == len(new), 'Hook cannot move existing addresses')
        entries.append(dict(name=name, address=f'0x{address:08x}', original=expected, new=new.hex()))
    init_new = struct.pack('<I', symbols['rt_init'] | 1)
    entries.append(dict(name='init_table', address=f'0x{target.init_table[0]:08x}',
                        original=target.init_table[1], new=init_new.hex()))
    for name, address, expected, fn_name in target.calls:
        new = branch(address, symbols[fn_name], True)
        require(len(bytes.fromhex(expected)) == len(new), 'Hook cannot move existing addresses')
        entries.append(dict(name=name, address=f'0x{address:08x}', original=expected, new=new.hex()))
    return entries


def _compile_runtime_artifacts(target: Target, variant: str, workdir: Path) -> tuple[bytes, dict[str, int], bytes, bytes, Path | None]:
    require(variant in ('dev', 'release'), 'Unknown variant')
    gcc = compiler()
    tmp_root = Path(os.environ['NEOS75_WORK_TMP']).expanduser().resolve() if os.environ.get('NEOS75_WORK_TMP') else (workdir / 'tmp')
    tmp_root.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, TEMP=str(tmp_root), TMP=str(tmp_root), TMPDIR=str(tmp_root), SOURCE_DATE_EPOCH='0')
    _write_target_header(target, workdir)
    # Generate trampoline symbols before linking; all code is after the suffix.
    asm = ['.syntax unified', '.thumb', '.section .text.trampolines,"ax",%progbits', '.balign 4']
    for _, address, expected, _, symbol in target.hooks:
        asm += [f'.global {symbol}', '.thumb_func', f'{symbol}:',
                '.byte ' + ','.join('0x'+expected[i:i+2] for i in range(0, len(expected), 2)),
                'ldr.w pc, 1f', '.balign 4', f'1: .word 0x{address+5:x}']
    tramp = workdir / 'trampolines.S'
    tramp.write_text('\n'.join(asm)+'\n', encoding='ascii')
    elf = workdir / f'rt_{variant}.elf'
    map_file = workdir / f'rt_{variant}.map'
    command = [str(gcc), '-mcpu=cortex-m3', '-mthumb', '-Os', '-g0', '-ffreestanding',
               '-fno-builtin', '-fno-common', '-fno-unwind-tables', '-fno-asynchronous-unwind-tables',
               '-fno-stack-protector', '-fstack-usage', '-Wall', '-Wextra', '-Werror',
               '-I', str(workdir),
               '-nostdlib', '-Wl,--build-id=none',
               f'-Wl,--defsym=CODE_ADDR=0x{target.code_addr:x}',
               '-Wl,-T,runtime.ld',
               '-Wl,-Map,'+str(map_file),
               '-o', str(elf), 'runtime.c', str(tramp)]
    if variant == 'release':
        command.insert(1, '-DRELEASE=1')
    subprocess.run(command, cwd=ROOT, env=env, check=True, capture_output=True)
    raw_symbols = subprocess.check_output([str(gcc.with_name(tool_name('nm'))), '-n', str(elf)], text=True, env=env)
    symbols = {parts[2]: int(parts[0], 16) for line in raw_symbols.splitlines()
               if len(parts := line.split()) == 3 and parts[1].upper() in ('T', 'B', 'R')}
    binary = workdir / f'rt_{variant}_code.bin'
    subprocess.run([str(gcc.with_name(tool_name('objcopy'))), '-O', 'binary',
                    '-j', '.text', str(elf), str(binary)], env=env, check=True, capture_output=True)
    code = binary.read_bytes()
    require(target.code_addr >= target.content_end and target.code_addr + len(code) <= 0x7f000,
            'Patch exceeds app region')
    su_file = workdir / f'rt_{variant}.elf-runtime.su'
    return code, symbols, elf.read_bytes(), map_file.read_bytes(), (su_file if su_file.is_file() else None)


def compile_runtime(target: Target, variant: str = 'release', outdir: Path | None = None) -> tuple[bytes, dict[str, int], list[dict[str, str]], dict]:
    """Compile the pure open-source runtime & patch table for `target` without touching any stock firmware."""
    require(variant in ('dev', 'release'), 'Unknown variant')
    if outdir is not None:
        outdir = Path(outdir).resolve()
        outdir.mkdir(parents=True, exist_ok=True)
    parent = outdir if outdir is not None else None
    with tempfile.TemporaryDirectory(dir=parent, prefix=f'.work_{target.name}_{variant}_') as tmp_str:
        code, symbols, _, _, _ = _compile_runtime_artifacts(target, variant, Path(tmp_str))
    patches = _compute_patch_entries(target, symbols)
    manifest = {
        'format': 1,
        'variant': variant,
        'target': target.name,
        'build_string': target.build_string,
        'proto_version': 2,
        'patch_version': PATCH_VERSION,
        'input_sha256': target.sha256,
        'approved_release_sha256': target.approved_release_sha256,
        'code_addr': f'0x{target.code_addr:08x}',
        'code_bytes': len(code),
        'code_sha256': digest(code),
        'symbols': {k: f'0x{v:08x}' for k, v in symbols.items()},
        'patches': patches,
    }
    if outdir is not None:
        _atomic_write(outdir / f'rt_{variant}_code.bin', code)
        _atomic_write(outdir / 'manifest.json', (json.dumps(manifest, indent=2) + '\n').encode('utf-8'))
    return code, symbols, patches, manifest


def load_prebuilt(target: Target, base_dir: Path | None = None) -> tuple[bytes, list[dict[str, str]], dict] | None:
    """Load and strictly validate a prebuilt pure-open-source release runtime for `target`.

    Returns None when no prebuilt manifest exists for `target`; raises ValueError if files exist
    but fail integrity or schema checks.
    """
    tdir = (Path(base_dir).expanduser().resolve() if base_dir is not None else prebuilt_dir()) / target.name
    manifest_path = tdir / 'manifest.json'
    code_path = tdir / 'rt_release_code.bin'
    if not manifest_path.is_file():
        return None
    require(code_path.is_file(), f'Prebuilt runtime binary missing for {target.name}: {code_path}')
    try:
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f'Invalid prebuilt manifest for {target.name}: {exc}') from exc
    require(isinstance(manifest, dict), f'Invalid prebuilt manifest structure for {target.name}')
    require(manifest.get('format') == 1, f'Unsupported prebuilt manifest format for {target.name}')
    require(manifest.get('variant') == 'release', f'Prebuilt manifest is not a release build for {target.name}')
    require(manifest.get('target') == target.name, f'Prebuilt target mismatch: {manifest.get("target")} != {target.name}')
    require(manifest.get('build_string') == target.build_string, f'Prebuilt build string mismatch for {target.name}')
    require(manifest.get('input_sha256') == target.sha256, f'Prebuilt input SHA-256 mismatch for {target.name}')
    require(manifest.get('approved_release_sha256') == target.approved_release_sha256,
            f'Prebuilt approved SHA-256 mismatch for {target.name}')
    require(int(str(manifest.get('code_addr', '0')), 16) == target.code_addr,
            f'Prebuilt code_addr mismatch for {target.name}')
    code = code_path.read_bytes()
    expected_size = target.known_patch_images[0][0] - (target.code_addr - BASE)
    require(len(code) == manifest.get('code_bytes') == expected_size and target.code_addr + len(code) <= 0x7f000,
            f'Prebuilt runtime size mismatch for {target.name}')
    require(digest(code) == manifest.get('code_sha256'), f'Prebuilt runtime SHA-256 mismatch for {target.name}')
    raw_patches = manifest.get('patches')
    symbols = manifest.get('symbols')
    required = {'rt_init', *(h[3] for h in target.hooks), *(c[3] for c in target.calls)}
    require(isinstance(symbols, dict) and required <= symbols.keys(), 'Missing prebuilt runtime symbols')
    parsed = {}
    for name in required:
        address = int(str(symbols[name]), 16)
        # nm emits instruction addresses, without the Thumb bit used in function pointers.
        require(target.code_addr <= address < target.code_addr + len(code) and address % 2 == 0,
                f'Invalid prebuilt Thumb symbol {name}')
        parsed[name] = address
    validated_patches = _compute_patch_entries(target, parsed)
    require(isinstance(raw_patches, list) and len(raw_patches) == len(validated_patches),
            f'Prebuilt patch slot count mismatch for {target.name}')
    for entry, expected in zip(raw_patches, validated_patches):
        name = expected['name']
        require(isinstance(entry, dict) and entry.get('name') == name
                and int(str(entry.get('address')), 16) == int(expected['address'], 16)
                and str(entry.get('original')).lower() == expected['original'].lower()
                and str(entry.get('new')).lower() == expected['new']
                and expected['new'] != expected['original'].lower(),
                f'Invalid prebuilt patch bytes or location for {name}')
    return code, validated_patches, manifest


def prebuilt_ready(base_dir: Path | None = None) -> bool:
    """Return True iff every supported target has a complete, valid prebuilt release runtime."""
    try:
        return all(load_prebuilt(t, base_dir) is not None for t in TARGETS)
    except ValueError:
        return False


def build_prebuilt_bundle(dest_dir: Path, variant: str = 'release') -> list[dict]:
    """Compile and validate prebuilt pure open-source runtimes for all supported targets."""
    require(variant == 'release', 'Prebuilt bundle only supports release variant')
    dest_dir = Path(dest_dir).resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)

    def _build_one(target: Target) -> dict:
        code, _, _, manifest = compile_runtime(target, variant, dest_dir / target.name)
        expected_code_len = target.known_patch_images[0][0] - (target.code_addr - BASE)
        require(len(code) == expected_code_len,
                f'Prebuilt runtime length mismatch for {target.name}: {len(code)} != {expected_code_len}')
        loaded = load_prebuilt(target, dest_dir)
        require(loaded is not None, f'Failed to verify prebuilt bundle for {target.name}')
        return manifest

    if len(TARGETS) <= 1:
        return [_build_one(t) for t in TARGETS]
    with ThreadPoolExecutor(max_workers=len(TARGETS)) as pool:
        return list(pool.map(_build_one, TARGETS))


def _publish_patch_outputs(outdir: Path, target: Target, variant: str, padded: bytes, image: bytes,
                           code: bytes, changes: list[dict[str, str]], symbols: dict[str, str],
                           *, source: str = 'gcc') -> dict:
    outdir = Path(outdir).resolve()
    outdir.mkdir(parents=True, exist_ok=True)
    _atomic_write(outdir / f'rt_{variant}_code.bin', code)
    product = outdir / f'neos75_rt_{variant}.bin'
    _atomic_write(product, image)
    diff_lines = ['address\toffset\toriginal\tpatched\n']
    for offset, new in enumerate(image):
        if padded[offset] != new:
            diff_lines.append(f'{BASE+offset:08X}\t{offset:06X}\t{padded[offset]:02X}\t{new:02X}\n')
    _atomic_write(outdir / f'neos75_rt_{variant}.diff.tsv', ''.join(diff_lines).encode('ascii'))
    metadata = dict(variant=variant, target=target.name, build_string=target.build_string,
                    proto_version=2, patch_version=PATCH_VERSION, source=source,
                    sha256=digest(image), input_sha256=target.sha256, bytes=len(image),
                    appended_start=f'0x{target.code_addr:08x}', appended_bytes=len(code), hooks=changes,
                    addrs={k: f'0x{v:08x}' for k, v in target.addrs.items()},
                    symbols=symbols,
                    qualification='OFFLINE EXPERIMENTAL; NOT HARDWARE VALIDATED')
    _atomic_write(outdir / f'neos75_rt_{variant}.json', (json.dumps(metadata, indent=2)+'\n').encode('utf-8'))
    _atomic_write(outdir / f'neos75_rt_{variant}.sha256', f'{digest(image)}  {product.name}\n'.encode('ascii'))
    return metadata


def apply_prebuilt(data: bytes, outdir: Path | None = None, *, base_dir: Path | None = None) -> tuple[bytes, dict]:
    """Apply a prebuilt pure-open-source release runtime to verified stock firmware without Arm GCC."""
    target, padded = check_input(data)
    loaded = load_prebuilt(target, base_dir)
    require(loaded is not None, f'未找到 {target.name} 的内置预编译补丁包')
    code, patches, manifest = loaded
    image = bytearray(padded[:target.code_addr-BASE] + code)
    for entry in patches:
        address = int(entry['address'], 16)
        expected = bytes.fromhex(entry['original'])
        new = bytes.fromhex(entry['new'])
        check_bytes(image, address, expected, entry['name'])
        require(len(expected) == len(new), 'Hook cannot move existing addresses')
        image[address-BASE:address-BASE+len(new)] = new
    product_bytes = bytes(image)
    actual_sha = digest(product_bytes)
    require(actual_sha in target.approved_release_shas,
            f'内置预编译补丁生成摘要（{actual_sha}）与 {target.name} 的已验收发布摘要'
            f'（{target.approved_release_sha256}）不一致')
    symbols = {str(k): str(v) for k, v in (manifest.get('symbols') or {}).items()}
    if outdir is not None:
        metadata = _publish_patch_outputs(outdir, target, 'release', padded, product_bytes,
                                          code, patches, symbols, source='prebuilt')
    else:
        metadata = dict(variant='release', target=target.name, build_string=target.build_string,
                        proto_version=2, patch_version=PATCH_VERSION, source='prebuilt',
                        sha256=actual_sha, input_sha256=target.sha256, bytes=len(product_bytes),
                        appended_start=f'0x{target.code_addr:08x}', appended_bytes=len(code), hooks=patches,
                        addrs={k: f'0x{v:08x}' for k, v in target.addrs.items()},
                        symbols=symbols,
                        qualification='OFFLINE EXPERIMENTAL; NOT HARDWARE VALIDATED')
    return product_bytes, metadata


def _write_target_header(target: Target, workdir: Path) -> Path:
    lines = [f'/* Auto-generated by make_patch.py for {target.name} ({target.build_string}). */']
    for key, val in target.addrs.items():
        lines.append(f'#define {key} 0x{val:08x}u')
    header = workdir / 'target_addrs.h'
    header.write_text('\n'.join(lines) + '\n', encoding='ascii')
    return header


def _atomic_write(path: Path, data: bytes) -> None:
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f'.{path.name}.', suffix='.tmp')
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def build(data, variant, outdir):
    target, padded = check_input(data)
    require(variant in ('dev', 'release'), 'Unknown variant')
    outdir = Path(outdir).resolve()
    outdir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=outdir, prefix=f'.work_{target.name}_{variant}_') as tmp_str:
        workdir = Path(tmp_str)
        code, symbols, elf_bytes, map_bytes, su_file = _compile_runtime_artifacts(target, variant, workdir)
        image = bytearray(padded[:target.code_addr-BASE] + code)
        changes = _compute_patch_entries(target, symbols)
        for entry in changes:
            address = int(entry['address'], 16)
            expected = bytes.fromhex(entry['original'])
            new = bytes.fromhex(entry['new'])
            check_bytes(image, address, expected, entry['name'])
            require(len(expected) == len(new), 'Hook cannot move existing addresses')
            image[address-BASE:address-BASE+len(new)] = new

        # Publish artifacts only after all validations succeed (including GCC .su stack report).
        _atomic_write(outdir / f'rt_{variant}.elf', elf_bytes)
        _atomic_write(outdir / f'rt_{variant}.map', map_bytes)
        if su_file is not None and su_file.is_file():
            _atomic_write(outdir / su_file.name, su_file.read_bytes())
        metadata = _publish_patch_outputs(
            outdir, target, variant, padded, bytes(image), code, changes,
            {k: f'0x{v:08x}' for k, v in symbols.items()}, source='gcc',
        )
    return bytes(image), metadata


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--input', type=Path, default=BACKUP)
    p.add_argument('--output', type=Path, default=ROOT/'build')
    p.add_argument('--variant', choices=['dev', 'release', 'both'], default='both')
    p.add_argument('--build-prebuilt', type=Path,
                   help='Compile pure open-source release runtimes for all supported targets into DIR (no stock dump needed)')
    args = p.parse_args()
    if args.build_prebuilt is not None:
        try:
            manifests = build_prebuilt_bundle(args.build_prebuilt)
        except subprocess.CalledProcessError as e:
            raise SystemExit(e.stderr.decode() if isinstance(e.stderr, bytes) else e.stderr) from e
        for m in manifests:
            print(f"prebuilt {m['target']}: {m['code_bytes']} bytes, code_sha256={m['code_sha256']}")
        return
    data = args.input.read_bytes()
    target, padded = check_input(data)
    print(f'target: {target.name} ({target.build_string})')
    variants = ('dev', 'release') if args.variant == 'both' else (args.variant,)
    outdir = args.output.resolve()

    def _build_variant(variant: str) -> tuple[str, dict]:
        _, meta = build(padded, variant, outdir)
        return variant, meta

    try:
        if len(variants) > 1:
            with ThreadPoolExecutor(max_workers=len(variants)) as pool:
                results = list(pool.map(_build_variant, variants))
        else:
            results = [_build_variant(variants[0])]
    except subprocess.CalledProcessError as e:
        raise SystemExit(e.stderr.decode() if isinstance(e.stderr, bytes) else e.stderr) from e
    for variant, meta in results:
        print(f'{variant}: {meta["sha256"]} ({meta["bytes"]} bytes)')


if __name__ == '__main__':
    main()
