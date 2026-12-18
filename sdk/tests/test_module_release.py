"""Exercise both signing and release selection with a disposable key, never the publisher's key."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize("platform,arch", [("win32", "x64"), ("darwin", "arm64")])
def test_module_release(tmp_path, monkeypatch, platform, arch):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required to sign module releases")
    repo = Path(__file__).resolve().parents[2]
    monkeypatch.syspath_prepend(str(repo / "tools"))
    import build_app
    import release

    app = tmp_path / "app"
    shell = app / "shell"
    shell.mkdir(parents=True)
    (tmp_path / "tools").mkdir()
    tool = tmp_path / "tools" / "update_key.cjs"
    shutil.copyfile(repo / "tools" / tool.name, tool)
    shutil.copyfile(repo / "app/shell/payload.py", shell / "payload.py")
    monkeypatch.setenv("NEOS75_SIGNING_KEY", str(tmp_path / "private" / "test.pem"))
    subprocess.run([node, tool, "init"], check=True)
    monkeypatch.setattr(build_app, "ROOT", tmp_path)
    monkeypatch.setattr(build_app, "APP", app)
    monkeypatch.setattr(build_app, "BUILD", tmp_path)
    monkeypatch.setattr(build_app, "MAC", platform == "darwin")
    resources = tmp_path / "resources"
    entries = ["app.asar", "build-info.json", "design/image", "flasher/flash", "sdk/test.py",
               "python/bin/python", "python/lib/site-packages/neos75screen/cli.py"]
    if platform == "darwin":
        entries.append("helpers/Neos75Helper")
    for entry in entries:
        file = resources / entry
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(b"test")
    electron = app / "node_modules/electron/package.json"
    electron.parent.mkdir(parents=True)
    electron.write_text(json.dumps({"version": "45.2.3"}), encoding="utf8")
    version = "1.2.3-beta.2"
    build_app.build_modules(resources, version, arch)
    assets = release.module_assets(tmp_path, version, platform, [arch])
    assert len(assets) == (9 if platform == "darwin" else 8)
    assert assets[-2].name.endswith("-files.n75")
    assert assets[-1].name.endswith("-modules.txt")
    publish = release.publish_assets(tmp_path, version, platform, [arch])
    assert publish == release.expected_release_assets(app / "dist", version, platform, [arch]) + assets
    for upload_only in (False, True):
        cmd = release.build_gh_publish_command(version, publish, upload_only=upload_only)
        assert all(str(asset) in cmd for asset in assets)
    assert not release.module_assets(tmp_path, version, platform, ["other"])
    original = assets[-2].read_bytes()
    assets[-2].write_bytes(b"0" * len(original))
    with pytest.raises(ValueError, match="文件索引校验"):
        release.module_assets(tmp_path, version, platform, [arch])
    assets[-2].write_bytes(original)
    assets[0].write_bytes(b"changed")
    with pytest.raises(ValueError, match="模块校验"):
        release.module_assets(tmp_path, version, platform, [arch])
    monkeypatch.setenv("NEOS75_SIGNING_KEY", str(tmp_path / "missing.pem"))
    build_app.build_modules(resources, version, arch)
    assert not release.module_assets(tmp_path, version, platform, [arch])
