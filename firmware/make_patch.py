"""Build deterministic patches for supported stock firmware builds, without USB access."""
from __future__ import annotations
import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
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
PATCH_VERSION = 6
RELEASE_FLAGS2 = 0x43F
RELEASE_V5_FLAGS2 = 0x03F
# Official single-channel patch releases. These are separate from the USB experiments.
V3_FACTORY = (278856, '209be02c12840aca1c424a83148292fb93a21b305d17b9787bc5c4137d836f73')
V3_CLOUD = (278856, 'f3a6b3825c9b4254918a604ba888a429eaf88a40dda3ee994e2c194c0d28c86f')
V4_FACTORY = (279912, 'a568158e861650bee8a53133ca2d0edef513837d7e81bc08eb4b5bb6856a3b3d')
V4_CLOUD = (279912, '603491195d19e307179f1196436b3b866d3653d2b0afffb4fca534f648612955')
V4_BETA = (402104, '594f7971888d7d8ad94031e8190adb41fe1ce8d5390d02d6dc089ca55f0e16b8')
V4_BETA_STRIPPED = (402104, '01b7e7acf69ffaf88d2a4826d979735a78c609239dec42cfebae6c4f65aa244e')
V3_RELEASES = {
    'factory_20260906_2318': (V3_FACTORY,),
    'cloud_20260906_2047': (V3_CLOUD,),
}
V4_RELEASES = {
    'factory_20260906_2318': (V4_FACTORY,),
    'cloud_20260906_2047': (V4_CLOUD,),
    'beta_20261111_0021': (V4_BETA, V4_BETA_STRIPPED),
}
V5_FACTORY = (282572, 'f1f4698fe3d5a9ced36a230715a739e9a25a52eb40113471441e17506bb272b8')
V5_CLOUD = (282572, 'c540774dd72b372b0c28ee446f70e9da9b2bab15483c720ba9269bf514a477eb')
V5_BETA = (404764, 'a005471d1a8a464b2ed71db312f942196d9108969919d9b12282becd5467a79c')
V5_BETA_STRIPPED = (404764, '8f5b88f15e26d02c07403ff8063978baeef50ffc3fa3e41d9671dc0b9e4e9ad1')
V5_RELEASES = {
    'factory_20260906_2318': (V5_FACTORY,),
    'cloud_20260906_2047': (V5_CLOUD,),
    'beta_20261111_0021': (V5_BETA, V5_BETA_STRIPPED),
}
EP0_PATCH_VERSION = 5  # frozen experimental variants, including "dual"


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
        approved_release_sha256='9a11156b84f95504e6a5fac0656312f314144519c100b8104baa6a13f390e6bb',
        known_patch_images=(
            (284314, '9a11156b84f95504e6a5fac0656312f314144519c100b8104baa6a13f390e6bb'),  # v6 release
            (284254, '95c58239ed535fae12dcae2cecd32a8662690f4764e9dcda884745fd2969ebae'),  # v6 dev
            V5_FACTORY,  # v5 release
            (282516, 'f7be1ffe920a00370f4e3472c73f8276fd04667f8a1e358e02d08201c6ffacee'),  # v5 dev
            V4_FACTORY,  # v4 release
            (279864, '92e50c5fc86697659f3d1b993e9ec6c88e48a54c26038d9e289b8c4c6fcf8c2f'),  # v4 dev
            (279912, '5b3a193ccf52c86757600d93e9f4163bbcc6138e48c6c027fbbb5f976dc8155c'),  # v3m candidate release (hw-verified)
            V3_FACTORY,  # v3l release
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
            ('flush_cb', 0x12ab4, '70b582b0', 'rt_flush_cb', 'stock_flush_cb'),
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
            'FN_LV_DISP_FLUSH_READY': 0x20824,
            'FN_BACKLIGHT_SET': 0x1dadc,
            'ADDR_BRIGHTNESS': 0x20004790,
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
        approved_release_sha256='25a9770826a9b505417cc295d4d74eb8f10ea4652480d00d9624c7ed9aca516b',
        known_patch_images=(
            (284314, '25a9770826a9b505417cc295d4d74eb8f10ea4652480d00d9624c7ed9aca516b'),  # v6 cloud 420 release
            (284254, 'cc60a19a477c5e992aea1d4bb3e5e6822c64c68ebaf07e7ae0abfb5f8e51a9a8'),  # v6 cloud 420 dev
            V5_CLOUD,  # v5 cloud 420 release
            (282516, '4a7d423f4ded826633bfaf8ef74a82a745324b174b8eada950d173e4411bc610'),  # v5 cloud 420 dev
            V4_CLOUD,  # v4 cloud 420 release
            (279864, 'bec874e5d38454a1953996ec2e09123d2e35725a4ca6b45d06c17fc34ef31e16'),  # v4 cloud 420 dev
            V3_CLOUD,  # v3l cloud 420 release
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
            ('flush_cb', 0x12ab4, '70b582b0', 'rt_flush_cb', 'stock_flush_cb'),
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
            'FN_LV_DISP_FLUSH_READY': 0x207c4,
            'FN_BACKLIGHT_SET': 0x1da78,
            'ADDR_BRIGHTNESS': 0x20004768,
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
        approved_release_sha256='8a88567a52c8924825e5d76178cf49c133af57b156361bbefe87de4b1984bc02',
        known_patch_images=(
            (406506, '8a88567a52c8924825e5d76178cf49c133af57b156361bbefe87de4b1984bc02'),  # v6 release, full
            (406506, '078214ca8b6266c3bf45f241f8348cfb2793d49ef2a0e21034174945b902f002'),  # v6 release, stripped
            (406446, '9642d8b652c59c71e44497923e1a7c5b02ba860d3ebd6554e53b6076bc2fbd2d'),  # v6 dev, full
            (406446, '96e6bd120216bb6dd1f0c1f22058f0d7694d7cc7ada06632aad9e1464ba244f2'),  # v6 dev, stripped
            # v5 release on full-DFU-suffix stock (GCC 14.3.1, code_addr 0x68800, 9500 B)
            V5_BETA,
            # v5 release on dfu-util-stripped stock (ubest_toolbox strips trailing 16-byte DFU 1.1 suffix)
            V5_BETA_STRIPPED,
            # v5 dev on full-DFU-suffix stock (GCC 14.3.1, code_addr 0x68800, 9444 B)
            (404708, '60ef453b1e6d7635e052f47234aabadb61b05f1908eb411ac1a93a5afba8684e'),
            # v5 dev on dfu-util-stripped stock
            (404708, '4f715579cbb264bd72ae5269391a86445d4f36121ea31d8d0feecb50f8df5152'),
            # v4 release on full-DFU-suffix stock (GCC 14.3.1, code_addr 0x68800, 6840 B)
            V4_BETA,
            # v4 release on dfu-util-stripped stock (ubest_toolbox strips trailing 16-byte DFU 1.1 suffix)
            V4_BETA_STRIPPED,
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
            ('flush_cb', 0x12dd4, '70b582b0', 'rt_flush_cb', 'stock_flush_cb'),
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
            'FN_LV_DISP_FLUSH_READY': 0x20bb8,
            'FN_BACKLIGHT_SET': 0x1de88,
            'ADDR_BRIGHTNESS': 0x200047d0,
        },
        code_addr=0x68800,
        label='2026-11 内测版',
        cdn_url=None,
        # Official ubest_toolbox (dfu-util) strips the 16-byte USB DFU 1.1 suffix before writing to flash.
        alt_stock_sha256='c9ee32bb7ba8a75d92153420c7b4108f909c2499fc09d312830bd681e8c10376',
        alt_content_end=0x687cc,
        alt_approved_release_sha256='078214ca8b6266c3bf45f241f8348cfb2793d49ef2a0e21034174945b902f002',
        ui_pack='ui_20261111',
    ),
)

# Backwards-compatible aliases for the original factory target.
SHA256 = TARGETS[0].sha256
CONTENT_END = TARGETS[0].content_end
HOOKS = TARGETS[0].hooks
SUPPORTED_SHAS = {sha: t for t in TARGETS for sha in t.stock_shas}

# The V6 runtime and the V5 USB experiments redirect two IRQ tail branches.
# Original dispatchers remain callable without replaying PC-relative code.
# Each pair is (B.W site, stock destination), after POP {r4-r6, lr}.
EP0_IRQ = {
    'factory_20260906_2318': ((0xb6f0, 0xb4c4), (0xb706, 0xafb0)),
    'cloud_20260906_2047':   ((0xb6fc, 0xb4d0), (0xb712, 0xafbc)),
    'beta_20261111_0021':    ((0xb710, 0xb4e4), (0xb726, 0xafd0)),
}
EP0_NAMES = ('ep0_setup', 'ep0_out')

# Startup unpacks the 34-byte HID report descriptor here. Feature-capable
# builds change its RAM copy and reuse the same two EP0 IRQ slots.
LAB_REPORT = {
    'factory_20260906_2318': 0x20003640,
    'cloud_20260906_2047':   0x2000361c,
    'beta_20261111_0021':    0x20003638,
}

# Only the composite build redirects the BL to USBD_Init and the USB IRQ
# vector in the App. The addresses below omit the Thumb bit.
BULK_IRQ_VECTOR = 0x8174
BULK_USB = {  # USBD_Init call site, stock USBD_Init, stock USB IRQ
    'factory_20260906_2318': (0xb360, 0xb154, 0xb634),
    'cloud_20260906_2047':   (0xb36c, 0xb160, 0xb640),
    'beta_20261111_0021':    (0xb380, 0xb174, 0xb654),
}

# Full padded stock digest -> exact trimmed experimental image. Keep separate
# from the release/prebuilt allow-list, including for DFU suffix variants.
EP0_IMAGES: dict[str, tuple[int, str]] = {
    TARGETS[2].alt_stock_sha256: (405820, '6f5af7f85891a44a576582684a7c1734be119c9e3adaa20ef1e00c4502d7e02c'),
    TARGETS[2].sha256: (405820, '64449efe623bf205941f59212385a894c696297a093ee397a289ea53f06320bd'),
    TARGETS[1].sha256: (283628, '5ddbf537a7639ca378ab947cd8c50724ad36f666a30b498cadcbd62eb03a9e39'),
    TARGETS[0].sha256: (283628, '3e85d5ff008492367dc2a066f41fe992775ee05b3564ed3ee5b0381f37a573aa'),
}


LAB_IMAGES: dict[str, tuple[int, str]] = {
    TARGETS[2].alt_stock_sha256: (406714, 'd9c07ccde15265c8ac9179a6b3c10bf0560f0472797267eb835a42298e371560'),
    TARGETS[2].sha256: (406714, '1f6d6558238f2891c1a9aaade33abbbab05d35e6b07617c02f794af98fdbe9cc'),
    TARGETS[1].sha256: (284522, '43f538fd39474138822ece9003bd13a2016642ea6913a693c64ab08457a43360'),
    TARGETS[0].sha256: (284522, 'c67b914ebff4841908d52b4a60a535848a12d120c59f6c038d170775b233d855'),
}


WIDE_IMAGES: dict[str, tuple[int, str]] = {
    TARGETS[2].alt_stock_sha256: (406866, 'dc0828c210d10312a81c63086c010bebaa74ca46cc6db3618d73551243ac11b0'),
    TARGETS[2].sha256: (406866, '8de9f2231500371b7b4cc15833fd2966192c7fc018961c82e45dc79db4706802'),
    TARGETS[1].sha256: (284658, 'a19fe51e9776a7e1786a503a9d77518ada1a66601da34915fb663450ca0a6fa6'),
    TARGETS[0].sha256: (284658, '81d705cad228220ee37d10b226700b914255844bf36267e3956d3a86b04530ee'),
}

BULK_IMAGES: dict[str, tuple[int, str]] = {
    TARGETS[2].alt_stock_sha256: (407921, 'c5ba691e2738f529d1eaf455479c53267c6675c539a0d40e01006f2a80418623'),
    TARGETS[2].sha256: (407921, '2431ab4afde5d77d2b489d8bbb1758cc6f690278aa924a3da33ca724b433f055'),
    TARGETS[1].sha256: (285713, '9ae9756a5ef2179660b5bceff586b742d876cb641b9f0ea063b3cc0319e4a543'),
    TARGETS[0].sha256: (285713, '159c38dcd3c60614e7dc11ab9be93be30261da5452d3086b182f6cf6b7b7d478'),
}

DUAL_IMAGES: dict[str, tuple[int, str]] = {
    TARGETS[2].alt_stock_sha256: (406526, '1e02783e87a3dba7e7105019d6015c692d7f0b038f4e2c3d430488d1ba9f840f'),
    TARGETS[2].sha256: (406526, '34f030e8edf2eb2504e20a1ff6fd3898fa27e7da7b47d109a4e50f84b7c68c4b'),
    TARGETS[1].sha256: (284334, '2765604842b0a89ceef314c857f84cbee7e860e3ac24bd5059046939ee8aaf0f'),
    TARGETS[0].sha256: (284334, '7bc75d4fd04341ef43f4bf5290e586d0c2402484da386d0afa44ba84d32e6a71'),
}

EP0_REGISTRIES = {'ep0': EP0_IMAGES, 'lab': LAB_IMAGES, 'wide': WIDE_IMAGES, 'bulk': BULK_IMAGES,
                  'dual': DUAL_IMAGES}


@dataclass(frozen=True)
class Release:
    flags: int
    flags2: int
    pins: dict[str, tuple[tuple[int, str], ...]] | None = None
    legacy: bool = False


# The default release uses each target's current pins. Earlier versions only
# support stock builds for which that exact release was published.
RELEASES = {
    PATCH_VERSION: Release(255, RELEASE_FLAGS2),
    5: Release(255, RELEASE_V5_FLAGS2, V5_RELEASES),
    4: Release(127, 0, V4_RELEASES, legacy=True),
    3: Release(127, 0, V3_RELEASES, legacy=True),
}
RELEASE_VERSIONS = tuple(RELEASES)
RELEASE_VARIANTS = {v: 'release' if v == PATCH_VERSION else f'release_v{v}' for v in RELEASES}
_VARIANT_VERSIONS = {variant: version for version, variant in RELEASE_VARIANTS.items()}


def release_targets(version: int) -> tuple[Target, ...]:
    pins = RELEASES[version].pins
    return tuple(t for t in TARGETS if pins is None or t.name in pins)


def prebuilt_subdir(version: int) -> Path:
    return Path() if version == PATCH_VERSION else Path(f'v{version}')


def release_target(target: Target, version: int) -> Target:
    """Select release pins without changing the stock, addresses or accepted restore identities."""
    if version == PATCH_VERSION:
        return target
    require(version in RELEASES, 'Unsupported release version')
    release = RELEASES[version]
    pins = (release.pins or {}).get(target.name)
    require(bool(pins), f'当前官方底包 {target.build_string} 没有 V{version} 正式版，不能跨底包刷写。')
    require(len(pins) == len(target.stock_shas) and all(pin in target.known_patch_images for pin in pins),
            f'Missing V{version} release fingerprint')
    hooks = tuple(h for h in target.hooks if h[0] != 'flush_cb') if release.legacy else target.hooks
    return replace(target, hooks=hooks, approved_release_sha256=pins[0][1],
                   alt_approved_release_sha256=pins[1][1] if len(pins) > 1 else None,
                   known_patch_images=pins + tuple(pin for pin in target.known_patch_images if pin not in pins))


def approved_sha(target: Target, stock: bytes, *, version: int = PATCH_VERSION) -> str:
    """Select the exact release pin for the verified, padded source image."""
    require(len(stock) == APP_SIZE, 'Expected a full stock App snapshot')
    target = release_target(target, version)
    sha = digest(stock)
    if sha == target.sha256:
        return target.approved_release_sha256
    if sha == target.alt_stock_sha256 and target.alt_approved_release_sha256:
        return target.alt_approved_release_sha256
    raise ValueError(f'Unsupported stock SHA-256 for {target.name}: {sha}')


def _patch_version(variant: str) -> int:
    if variant in _VARIANT_VERSIONS:
        return _VARIANT_VERSIONS[variant]
    return EP0_PATCH_VERSION if variant in EP0_REGISTRIES else PATCH_VERSION


def _runtime_target(target: Target, variant: str) -> Target:
    """Use the same driver addresses for source builds and prebuilt bundles."""
    if variant in _VARIANT_VERSIONS and variant != 'release':
        return release_target(target, _patch_version(variant))
    setup, out = EP0_IRQ[target.name]
    addrs = dict(target.addrs, FN_EP0_SETUP=setup[1], FN_EP0_OUT=out[1])
    if variant != 'ep0':
        addrs['ADDR_LAB_REPORT'] = LAB_REPORT[target.name]
    if variant == 'bulk':
        _, init, irq = BULK_USB[target.name]
        addrs.update(FN_USBD_INIT=init, FN_USBD_IRQ=irq)
    return replace(target, addrs=addrs)


def ep0_fingerprint(stock: bytes, variant: str = 'ep0') -> tuple[int, str]:
    require(variant in EP0_REGISTRIES, 'Unknown EP0 variant')
    match = EP0_REGISTRIES[variant].get(digest(stock))
    if not match:
        raise ValueError(f'此原厂固件没有登记的 EP0 实验构建（{variant}）')
    return match


def ep0_variant(device_app: bytes, target: Target) -> str | None:
    """Identify only complete, registered EP0 snapshots with a fully erased tail."""
    if len(device_app) != APP_SIZE:
        return None
    for variant, images in EP0_REGISTRIES.items():
        for stock_sha in target.stock_shas:
            entry = images.get(stock_sha)
            if entry:
                size, sha = entry
                if digest(device_app[:size]) == sha and device_app[size:] == b'\xff' * (APP_SIZE - size):
                    return variant
    return None


def _bulk_originals(target: Target) -> tuple[tuple[int, str], ...]:
    site, init, irq = BULK_USB[target.name]
    return ((site, branch(site, init, True).hex()), (BULK_IRQ_VECTOR, struct.pack('<I', irq | 1).hex()))


def ep0_slots(device_app: bytes, target: Target) -> tuple[tuple[int, str], ...]:
    """Never treat arbitrary changes in the USB driver as restorable slots."""
    if len(device_app) != APP_SIZE:
        return ()
    slots = tuple((site, branch(site, dest).hex()) for site, dest in EP0_IRQ[target.name])
    if all(device_app[site-BASE:site-BASE+4] == bytes.fromhex(raw) for site, raw in slots):
        return ()  # stock and pre-V6 builds without an EP0 hook
    variant = ep0_variant(device_app, target)
    if variant is None and not any(
        digest(device_app[:size]) == sha and device_app[size:] == b'\xff' * (APP_SIZE - size)
        for size, sha in target.known_patch_images
    ):
        return ()
    return slots + _bulk_originals(target) if variant == 'bulk' else slots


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
    for name, address, expected in _expected_patch_slots(target):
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
        slots.extend(ep0_slots(device_app, target))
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
    slots.extend((name, site, branch(site, dest).hex())
                 for name, (site, dest) in zip(EP0_NAMES, EP0_IRQ[target.name]))
    return slots


def _check_symbols(target: Target, code: bytes, symbols: dict[str, int], *, ep0: bool = True) -> None:
    required = {'rt_init', *(h[3] for h in target.hooks), *(c[3] for c in target.calls),
                *('rt_' + name for name in EP0_NAMES if ep0)}
    require(required <= symbols.keys(), 'Missing runtime entry point')
    # nm emits instruction addresses, without the Thumb bit used in function pointers.
    for name in required:
        address = symbols[name]
        require(target.code_addr <= address < target.code_addr + len(code) and address % 2 == 0,
                f'Invalid Thumb symbol {name}')
    require(len({symbols[name] for name in required}) == len(required), 'Duplicate runtime entry point')


def _compute_patch_entries(target: Target, symbols: dict[str, int], *, ep0: bool = True) -> list[dict[str, str]]:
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
    if not ep0:
        return entries
    for name, (site, dest) in zip(EP0_NAMES, EP0_IRQ[target.name]):
        entries.append(dict(name=name, address=f'0x{site:08x}',
                            original=branch(site, dest).hex(), new=branch(site, symbols['rt_' + name]).hex()))
    return entries


def _compile_runtime_artifacts(target: Target, variant: str, workdir: Path) -> tuple[bytes, dict[str, int], bytes, bytes, Path | None]:
    require(variant == 'dev' or variant in _VARIANT_VERSIONS or variant in EP0_REGISTRIES, 'Unknown variant')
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
    legacy = variant in _VARIANT_VERSIONS and RELEASES[_patch_version(variant)].legacy
    source = 'runtime_legacy.c' if legacy else 'runtime.c'
    command = [str(gcc), '-mcpu=cortex-m3', '-mthumb', '-Os', '-g0', '-ffreestanding',
               '-fno-builtin', '-fno-common', '-fno-unwind-tables', '-fno-asynchronous-unwind-tables',
               '-fno-stack-protector', '-fstack-usage', '-Wall', '-Wextra', '-Werror',
               '-I', str(workdir),
               '-nostdlib', '-Wl,--build-id=none',
               f'-Wl,--defsym=CODE_ADDR=0x{target.code_addr:x}',
               '-Wl,-T,runtime.ld',
               '-Wl,-Map,'+str(map_file),
               '-o', str(elf), source, str(tramp)]
    if legacy:
        command.insert(1, '-Wl,--defsym=LEGACY_RUNTIME=1')
    if variant in _VARIANT_VERSIONS or variant in EP0_REGISTRIES:
        command.insert(1, '-DRELEASE=1')
    command.insert(1, f'-DPATCH_VERSION={_patch_version(variant)}')
    if variant in ('release', 'dev', 'dual'):
        command.insert(1, '-DDUAL_HID=1')
    elif variant in EP0_REGISTRIES:
        command.insert(1, '-DEP0_BENCH=1')
    if variant in ('lab', 'wide', 'bulk'):
        command.insert(1, '-DEP0_LAB=1')
    if variant in ('wide', 'bulk'):
        command.insert(1, '-DEP0_WIDE=1')
    if variant == 'bulk':
        command.insert(1, '-DEP0_BULK=1')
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
    _check_symbols(target, code, symbols, ep0=variant in ('dev', 'release') or variant in EP0_REGISTRIES)
    su_file = workdir / f'rt_{variant}.elf-{Path(source).stem}.su'
    return code, symbols, elf.read_bytes(), map_file.read_bytes(), (su_file if su_file.is_file() else None)


def compile_runtime(target: Target, variant: str = 'release', outdir: Path | None = None) -> tuple[bytes, dict[str, int], list[dict[str, str]], dict]:
    """Compile the pure open-source runtime & patch table for `target` without touching any stock firmware."""
    require(variant == 'dev' or variant in _VARIANT_VERSIONS, 'Unknown variant')
    target = _runtime_target(target, variant)
    if outdir is not None:
        outdir = Path(outdir)
        outdir.mkdir(parents=True, exist_ok=True)
        outdir = outdir.resolve()  # resolve existing parents only, for GNU paths on Windows
    parent = outdir if outdir is not None else None
    with tempfile.TemporaryDirectory(dir=parent, prefix=f'.work_{target.name}_{variant}_') as tmp_str:
        code, symbols, _, _, _ = _compile_runtime_artifacts(target, variant, Path(tmp_str))
    patches = _compute_patch_entries(target, symbols, ep0=variant in ('dev', 'release') or variant in EP0_REGISTRIES)
    manifest = {
        'format': 1,
        'variant': 'dev' if variant == 'dev' else 'release',
        'target': target.name,
        'build_string': target.build_string,
        'proto_version': 2,
        'patch_version': _patch_version(variant),
        'input_sha256': target.sha256,
        'approved_release_sha256': target.approved_release_sha256,
        'code_addr': f'0x{target.code_addr:08x}',
        'code_bytes': len(code),
        'code_sha256': digest(code),
        'symbols': {k: f'0x{v:08x}' for k, v in symbols.items()},
        'patches': patches,
    }
    if outdir is not None:
        _atomic_write(outdir / f"rt_{manifest['variant']}_code.bin", code)
        _atomic_write(outdir / 'manifest.json', (json.dumps(manifest, indent=2) + '\n').encode('utf-8'))
    return code, symbols, patches, manifest


def load_prebuilt(target: Target, base_dir: Path | None = None, *, version: int = PATCH_VERSION) -> tuple[bytes, list[dict[str, str]], dict] | None:
    """Load and strictly validate a prebuilt pure-open-source release runtime for `target`.

    Returns None when no prebuilt manifest exists for `target`; raises ValueError if files exist
    but fail integrity or schema checks.
    """
    target = release_target(target, version)
    root = Path(base_dir).expanduser().resolve() if base_dir is not None else prebuilt_dir()
    tdir = root / prebuilt_subdir(version) / target.name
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
    require(manifest.get('proto_version') == 2 and manifest.get('patch_version') == version,
            f'Prebuilt version mismatch for {target.name}')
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
    require(isinstance(symbols, dict), 'Missing prebuilt runtime symbols')
    parsed = {name: int(str(value), 16) for name, value in symbols.items()}
    _check_symbols(target, code, parsed, ep0=version == PATCH_VERSION)
    validated_patches = _compute_patch_entries(target, parsed, ep0=version == PATCH_VERSION)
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


def prebuilt_ready(base_dir: Path | None = None, *, version: int = PATCH_VERSION) -> bool:
    """Return True iff every supported target has a complete, valid prebuilt release runtime."""
    try:
        return all(load_prebuilt(t, base_dir, version=version) is not None for t in release_targets(version))
    except ValueError:
        return False


def build_prebuilt_bundle(dest_dir: Path, variant: str = 'release') -> list[dict]:
    """Compile and validate prebuilt pure open-source runtimes for all supported targets."""
    require(variant in _VARIANT_VERSIONS, 'Prebuilt bundle only supports release variants')
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_dir = dest_dir.resolve()

    def _build_one(target: Target) -> dict:
        version = _patch_version(variant)
        target = release_target(target, version)
        folder = dest_dir / prebuilt_subdir(version)
        code, _, _, manifest = compile_runtime(target, variant, folder / target.name)
        expected_code_len = target.known_patch_images[0][0] - (target.code_addr - BASE)
        require(len(code) == expected_code_len,
                f'Prebuilt runtime length mismatch for {target.name}: {len(code)} != {expected_code_len}')
        loaded = load_prebuilt(target, dest_dir, version=version)
        require(loaded is not None, f'Failed to verify prebuilt bundle for {target.name}')
        return manifest

    targets = release_targets(_patch_version(variant))
    with ThreadPoolExecutor(max_workers=len(targets)) as pool:
        return list(pool.map(_build_one, targets))


def build_all_releases(dest_dir: Path) -> list[dict]:
    return [m for variant in RELEASE_VARIANTS.values() for m in build_prebuilt_bundle(dest_dir, variant)]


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
                    proto_version=2, patch_version=_patch_version(variant), source=source,
                    sha256=digest(image), input_sha256=digest(padded), bytes=len(image),
                    appended_start=f'0x{target.code_addr:08x}', appended_bytes=len(code), hooks=changes,
                    addrs={k: f'0x{v:08x}' for k, v in target.addrs.items()},
                    symbols=symbols,
                    qualification='OFFLINE EXPERIMENTAL; NOT HARDWARE VALIDATED')
    _atomic_write(outdir / f'neos75_rt_{variant}.json', (json.dumps(metadata, indent=2)+'\n').encode('utf-8'))
    _atomic_write(outdir / f'neos75_rt_{variant}.sha256', f'{digest(image)}  {product.name}\n'.encode('ascii'))
    return metadata


def _apply_entries(target: Target, padded: bytes, code: bytes, patches: list[dict[str, str]]) -> bytes:
    """Verify the original EP0 return sequences and every patched word on both build paths."""
    for name, (site, _) in zip(EP0_NAMES, EP0_IRQ[target.name]):
        check_bytes(padded, site - 4, bytes.fromhex('bde87040'), name + '_pop')
    image = bytearray(padded[:target.code_addr-BASE] + code)
    for entry in patches:
        address = int(entry['address'], 16)
        expected = bytes.fromhex(entry['original'])
        new = bytes.fromhex(entry['new'])
        check_bytes(image, address, expected, entry['name'])
        require(len(expected) == len(new), 'Hook cannot move existing addresses')
        image[address-BASE:address-BASE+len(new)] = new
    return bytes(image)


def apply_prebuilt(data: bytes, outdir: Path | None = None, *, base_dir: Path | None = None,
                   version: int = PATCH_VERSION) -> tuple[bytes, dict]:
    """Apply a prebuilt pure-open-source release runtime to verified stock firmware without Arm GCC."""
    target, padded = check_input(data)
    require(version in RELEASES, 'Unsupported release version')
    variant = RELEASE_VARIANTS[version]
    target = _runtime_target(target, variant)
    loaded = load_prebuilt(target, base_dir, version=version)
    require(loaded is not None, f'未找到 {target.name} 的内置预编译补丁包')
    code, patches, manifest = loaded
    product_bytes = _apply_entries(target, padded, code, patches)
    actual_sha = digest(product_bytes)
    expected_sha = approved_sha(target, padded)
    require(actual_sha == expected_sha,
            f'内置预编译补丁生成摘要（{actual_sha}）与 {target.name} 的已验收发布摘要'
            f'（{expected_sha}）不一致')
    symbols = {str(k): str(v) for k, v in (manifest.get('symbols') or {}).items()}
    if outdir is not None:
        metadata = _publish_patch_outputs(outdir, target, variant, padded, product_bytes,
                                          code, patches, symbols, source='prebuilt')
    else:
        metadata = dict(variant=variant, target=target.name, build_string=target.build_string,
                        proto_version=2, patch_version=version, source='prebuilt',
                        sha256=actual_sha, input_sha256=digest(padded), bytes=len(product_bytes),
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
    require(variant == 'dev' or variant in _VARIANT_VERSIONS or variant in EP0_REGISTRIES, 'Unknown variant')
    target = _runtime_target(target, variant)
    # Resolve only after creating the directory. On Windows, resolving a
    # missing directory can return a device path that Arm GCC cannot open.
    outdir = Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    outdir = outdir.resolve()
    with tempfile.TemporaryDirectory(dir=outdir, prefix=f'.work_{target.name}_{variant}_') as tmp_str:
        workdir = Path(tmp_str)
        code, symbols, elf_bytes, map_bytes, su_file = _compile_runtime_artifacts(target, variant, workdir)
        changes = _compute_patch_entries(target, symbols, ep0=variant in ('dev', 'release') or variant in EP0_REGISTRIES)
        if variant == 'bulk':
            (site, original_bl), (vector, original_irq) = _bulk_originals(target)
            changes.append(dict(name='bulk_init', address=f'0x{site:08x}', original=original_bl,
                                new=branch(site, symbols['rt_bulk_init'], True).hex()))
            changes.append(dict(name='bulk_irq', address=f'0x{vector:08x}', original=original_irq,
                                new=struct.pack('<I', symbols['rt_bulk_irq'] | 1).hex()))
        image = _apply_entries(target, padded, code, changes)
        if variant in _VARIANT_VERSIONS and variant != 'release':
            require(digest(image) == approved_sha(target, padded),
                    f'V{_patch_version(variant)} release SHA-256 mismatch')

        # Publish artifacts only after all validations succeed (including GCC .su stack report).
        _atomic_write(outdir / f'rt_{variant}.elf', elf_bytes)
        _atomic_write(outdir / f'rt_{variant}.map', map_bytes)
        if su_file is not None and su_file.is_file():
            _atomic_write(outdir / su_file.name, su_file.read_bytes())
        metadata = _publish_patch_outputs(
            outdir, target, variant, padded, image, code, changes,
            {k: f'0x{v:08x}' for k, v in symbols.items()}, source='gcc',
        )
    return image, metadata


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--input', type=Path, default=BACKUP)
    p.add_argument('--output', type=Path, default=ROOT/'build')
    p.add_argument('--variant', choices=['dev', *RELEASE_VARIANTS.values(), 'both', *EP0_REGISTRIES], default='both')
    p.add_argument('--build-prebuilt', type=Path,
                   help='Compile pure open-source release runtimes for all supported targets into DIR (no stock dump needed)')
    args = p.parse_args()
    if args.build_prebuilt is not None:
        if args.variant in EP0_REGISTRIES:
            p.error('EP0 实验版不可用于预编译发布包')
        try:
            manifests = build_all_releases(args.build_prebuilt)
        except subprocess.CalledProcessError as e:
            raise SystemExit(e.stderr.decode() if isinstance(e.stderr, bytes) else e.stderr) from e
        for m in manifests:
            print(f"prebuilt V{m['patch_version']} {m['target']}: {m['code_bytes']} bytes, code_sha256={m['code_sha256']}")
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
