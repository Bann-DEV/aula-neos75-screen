"""Package for the host architecture in isolation, then test two Electron launches without HID."""
import json
import subprocess
import sys
import tempfile
from pathlib import Path

import build_app as build


def main():
    arch = build.host_arch()
    version = json.loads((build.APP / "package.json").read_text(encoding="utf8"))["version"]
    prebuilt = build.load_prebuilt_bundle(Path(sys.argv[1]))
    with tempfile.TemporaryDirectory(dir=build.APP, prefix="dist-module-test-") as temp:
        folder = Path(temp)
        out = folder / "dist"
        res = folder / "resources"
        wheel = build._build_sdk_wheel(folder / "wheel")
        build._stage_arch(version, arch, prebuilt, res_dir=res, sdk_wheel=wheel, run_icon=False,
                          sync_fonts=False, run_smoke=False)
        cfg = build._write_eb_config(folder / "config.json", out_dir=out, res_dir=res)
        build.run([*build._electron_builder_cmd(), "--mac" if build.MAC else "--win", "dir",
                   f"--{arch}", "--publish", "never", "--config", cfg], cwd=build.APP)
        bundle = build.unpacked_dir_for(out, arch)
        resources = bundle / ("Contents/Resources" if build.MAC else "resources")
        build.smoke(resources, arch=arch)
        subprocess.run(["node", build.ROOT / "tools/smoke_modules.cjs", resources], check=True)


if __name__ == "__main__":
    main()
