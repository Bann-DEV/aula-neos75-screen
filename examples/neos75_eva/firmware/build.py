# SPDX-License-Identifier: GPL-3.0-only
"""Offline reproducibility check for EVA Alpha 2. No device access."""
import argparse
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types

ROOT = Path(__file__).resolve().parent
UPSTREAM = {
    'runtime.c': '6b240e001485c9b7cec4d77b6a58abc0802e059dcf2c916f73c19002f41eb1ce',
    'runtime.ld': 'e98f8ffcaec76b5211ee93c8e2df6ecacd768bdca9563d84b7a45b45f8637cd8',
    'dual_hid.h': '89c651590f369a0c473b5f10be721bfb2ecd03e5b0b68d973592d92d48d8055e',
    'hid_feature.h': '0edc78ee04a1612806bde04e26190eaf108b9db9b9885b8555760c5542e16389',
    'make_patch.py': '88c39b2631642a7c45127407f45dfdf72f4c2ddb4fb5f2fb5dd290478f5226c6',
}
ASSETS = {
    'glyphs': 'de7b37c6bd05992dd781581664d3c703ab90a3ae147242865c852df25d762385',
    'segments': '2d2fda51e54c02981297658f862b9aa37e04d0fa2e5c22b39bdfea4b158530e7',
    'metal': '386fc020bdf8bdc875469e681a88b88be216321f0fd8a0f67f26ca61f88f416f',
}
TARGET = 'factory_20260906_2318'
STOCK = '66679ff2cb06ab5a5e47673f679e14e68bf2082fb6401b3808ca58d7f2e1a40c'
EVA = '95690a62ab4c20636c5a9079450993a8bedc757d3e563ee873799a5a3b8603ca'
APP_SIZE = 0x77000


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def check(data, digest, name):
    require(hashlib.sha256(data).hexdigest() == digest, f'{name} SHA-256 不匹配')


def generate(work):
    for name, digest in ASSETS.items():
        exe = work / ('make_' + name)
        cmd = ['xcrun', 'clang', '-O2', '-o', exe]
        if name == 'glyphs':
            cmd.extend(['-fobjc-arc', '-framework', 'Foundation', '-framework', 'CoreText',
                        '-framework', 'CoreGraphics', ROOT / 'make_glyphs.m'])
        else:
            cmd.extend(['-std=c11', ROOT / f'make_{name}.c'])
        subprocess.run(cmd, check=True)
        data = subprocess.check_output([exe])
        check(data, digest, name + '.h')
        (work / (name + '.h')).write_bytes(data)


def compile_app(work, upstream, stock):
    # Never modify the user's upstream checkout. Execute only the exact
    # checked source bytes, without resolving a sibling .pyc file.
    for name, digest in UPSTREAM.items():
        data = (upstream / name).read_bytes()
        check(data, digest, name)
        (work / name).write_bytes(data)
    for name in ('offline.inc', 'controls.h', 'eva.c', 'eva.h',
                 'workspace.h', 'render.c', 'render.h'):
        (work / name).write_bytes((ROOT / name).read_bytes())
    subprocess.run(['patch', '-s', '-F', '0', '-p0', '-i', ROOT / 'runtime.patch'],
                   cwd=work, stdin=subprocess.DEVNULL, check=True)
    src = work / 'make_patch.py'
    mod = types.ModuleType('neos75_v1142_build')
    mod.__file__ = str(src)
    sys.modules[mod.__name__] = mod
    exec(compile(src.read_bytes(), str(src), 'exec'), mod.__dict__)
    require((mod.BASE, mod.APP_SIZE, mod.PATCH_VERSION) == (0x8000, APP_SIZE, 6),
            '应用区布局或 V6 版本不符')
    target, _ = mod.check_input(stock)
    require(target.name == TARGET, '仅支持 2318 原厂底包')
    version = subprocess.check_output([mod.compiler(), '--version'], text=True)
    require('14.3.Rel1' in version.splitlines()[0], '需要 Arm GNU Toolchain 14.3.Rel1')
    generate(work)
    image, meta = mod.build(stock, 'dev', work / 'obj')
    require(meta['target'] == TARGET and meta['variant'] == 'dev'
            and len(image) == 407317, '构建目标或长度不符')
    check(image, EVA, 'Alpha 2')
    return image


def main():
    parser = argparse.ArgumentParser(description='Alpha 2 离线复现，不连接设备。')
    parser.add_argument('--stock', required=True, type=Path, help='本机 2318 原厂 App 完整备份')
    parser.add_argument('--upstream', required=True, type=Path, help='含 make_patch.py 的 v1.14.2 固件目录')
    parser.add_argument('--toolchain', required=True, type=Path, help='含 bin 目录的 Arm GNU 工具链根目录')
    parser.add_argument('--output', type=Path, help='可选，本地私有输出。默认只校验。')
    args = parser.parse_args()
    require(sys.platform == 'darwin', '本复现流程依赖 macOS CoreText')
    require(args.stock.is_file() and args.stock.stat().st_size == APP_SIZE,
            '请输入 487424 字节原厂应用区备份')
    stock = args.stock.read_bytes()
    check(stock, STOCK, '原厂应用区')
    if args.output:
        require(ROOT.parent not in args.output.resolve().parents,
                '输出目录必须位于本仓库之外')
        require(not args.output.exists(), '目标已存在，拒绝覆盖')
    os.umask(0o077)
    os.environ['NEOS75_TOOLCHAIN'] = str(args.toolchain.resolve())
    os.environ.pop('NEOS75_WORK_TMP', None)
    with tempfile.TemporaryDirectory(prefix='eva-alpha2-') as tmp:
        image = compile_app(Path(tmp), args.upstream, stock)
    print(f'Alpha 2 复现成功，{len(image)} 字节，SHA-256 {EVA}')
    if args.output:
        with args.output.open('xb') as f:
            f.write(image)
        check(args.output.read_bytes(), EVA, '输出文件')
        print('本地私有文件含原厂程序，请勿公开。未刷写设备。')
    else:
        print('仅作离线比对，未保留镜像，未刷写设备。')


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        sys.exit(f'构建停止，禁止使用未验证结果。{error}')
